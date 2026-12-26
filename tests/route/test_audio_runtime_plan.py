# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from jasper.active_speaker.graph import output_contract as oc
from jasper.active_speaker.graph.emit.parked import emit_active_speaker_parked_config
from jasper.fanin import coupling as fc
from jasper.fanin.coupling import (
    COUPLING_SHM_RING,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_CAPTURE_DEVICE,
    RING_PLAYBACK_DEVICE,
    TRANSPORT_DAC_CONTENT_RING,
)
from jasper.grouping.config import GroupingConfig, is_active_member
from jasper.multiroom.grouping_env import (
    LANE_REFUSED_ACTIVE_ENDPOINT,
    LANE_REFUSED_FLAT_OUTPUT_DENIED,
    member_lane_decision,
    outputd_grouping_env,
)
from jasper.output.dac import APPLE_USB_C_DONGLE_ID, HIFIBERRY_DAC8X_ID
from jasper.platform.env_load import EnvFileState
from jasper.route import plan as audio_plan
from jasper.route import ring_readiness, transport_coherence
from jasper.route.dac_content_ring import DAC_CONTENT_RING_FILE, DAC_CONTENT_RING_PCM
from jasper.route.observe import output_endpoint_evidence_from_statefiles, validate_outputd_env
from jasper.route.plan import (
    build_audio_runtime_plan,
    build_audio_runtime_plan_from_system,
    outputd_latency_floor,
    resolve_audio_route_profile,
    route_owned_env_actions,
)
from jasper.active_speaker.tune.apply.carrier import apply_capture_precedence
from jasper.active_speaker.graph.ring_wire import capture_kwargs_for_coupling
from jasper.route.settings import (
    AUDIO_ROUTE_PROFILE_KEY,
    FANIN_USB_DIRECT_PERIOD_KEY,
    OUTPUTD_DAC_BUFFER_KEY,
    ROUTE_CORRECTED_48K,
    ROUTE_USB_LOW_LATENCY_48K,
)
from jasper.route.transport_coherence import transport_coherence_errors, transport_topology_for_coupling

CHUNK, TARGET = "JASPER_CAMILLA_CHUNKSIZE", "JASPER_CAMILLA_TARGET_LEVEL"
LOW_LATENCY = {AUDIO_ROUTE_PROFILE_KEY: ROUTE_USB_LOW_LATENCY_48K}
MEMBER_LANE = {"JASPER_OUTPUTD_DAC_CONTENT_LANE": "1"}


def _graph(capture: str = RING_CAPTURE_DEVICE, playback: str = RING_PLAYBACK_DEVICE, geometry: str = "") -> str:
    return (f"devices:\n  samplerate: 48000\n{geometry}"
            f"  capture:\n    type: Alsa\n    device: {capture}\n"
            f"  playback:\n    type: Alsa\n    device: {playback}\n")


def _statefile(tmp_path, name: str, graph: str | None):
    """A CamillaDSP statefile that names a graph; ``None`` leaves the graph out."""
    config, statefile = tmp_path / f"{name}.yml", tmp_path / f"{name}-statefile.yml"
    if graph is not None:
        config.write_text(graph, encoding="utf-8")
    statefile.write_text(f"config_path: {config}\n", encoding="utf-8")
    return statefile


# --- the plan ---------------------------------------------------------------


def test_plan_reports_the_emitted_geometry_the_config_declares(tmp_path):
    """POLICY and EMITTED are two facts, and the plan reports both."""
    config = tmp_path / "sound_current.yml"
    config.write_text(_graph(geometry="  chunksize: 256\n  target_level: 1536\n"))

    plan = build_audio_runtime_plan(
        route_mode="solo", outputd_env={CHUNK: "1024", TARGET: "2048"}, correction_config_path=str(config))

    assert [plan.setting(key).value for key in (CHUNK, TARGET)] == [1024, 2048]
    assert plan.to_dict()["camilla_emitted"] == plan.camilla_emitted.to_dict() == {
        "config_path": str(config),
        "chunksize": 256,
        "target_level": 1536,
        "capture_device": RING_CAPTURE_DEVICE,
        "playback_device": RING_PLAYBACK_DEVICE,
    }
    # No config to read is reported as no observation, never as a guess.
    assert build_audio_runtime_plan(route_mode="solo").camilla_emitted is None


# No profile declares the two Camilla keys: a graph with a ring end takes
# RING_CAMILLA_GEOMETRY.
@pytest.mark.parametrize(("profile_id", "base_env", "outputd_env", "overrides", "written"), [
    (APPLE_USB_C_DONGLE_ID, {}, {}, {}, {OUTPUTD_DAC_BUFFER_KEY: "256"}),
    (HIFIBERRY_DAC8X_ID, {}, {}, {}, {OUTPUTD_DAC_BUFFER_KEY: "256"}),
    # An operator key wins by removing the generated one.
    (APPLE_USB_C_DONGLE_ID, {OUTPUTD_DAC_BUFFER_KEY: "512"}, {OUTPUTD_DAC_BUFFER_KEY: "256"}, {}, {}),
    ("unknown", {}, {CHUNK: "256", TARGET: "1536"}, {}, {}),
    (APPLE_USB_C_DONGLE_ID, {CHUNK: "512"}, {}, {CHUNK: "384"}, {CHUNK: "384", OUTPUTD_DAC_BUFFER_KEY: "256"}),
], ids=["apple-dongle", "dac8x", "operator-owned", "unrecognized-dac", "lab-override"])
def test_the_latency_floor_writes_what_the_dac_declares_and_removes_the_rest(
        profile_id, base_env, outputd_env, overrides, written):
    _, actions = outputd_latency_floor(
        profile_id=profile_id, base_env=base_env, outputd_env=outputd_env, overrides=overrides)
    assert [(action.action, action.key, action.value) for action in actions] == [
        ("set", key, written[key]) if key in written else ("unset", key, "")
        for key in (CHUNK, TARGET, OUTPUTD_DAC_BUFFER_KEY)]


@pytest.mark.parametrize(("env", "route_id", "low_latency", "warns"), [
    ({}, ROUTE_CORRECTED_48K, False, False),
    ({AUDIO_ROUTE_PROFILE_KEY: "fastish"}, ROUTE_CORRECTED_48K, False, True),
    (LOW_LATENCY, ROUTE_USB_LOW_LATENCY_48K, True, False),
], ids=["default", "invalid", "usb-low-latency"])
def test_the_route_profile_claims_low_latency_only_with_direct_capture(env, route_id, low_latency, warns):
    profile = resolve_audio_route_profile(env)
    assert (profile.route_id, bool(profile.warnings)) == (route_id, warns)
    assert (profile.low_latency_claim, profile.fanin_usb_direct_required, profile.fanin_input_resampler_required) == (
        (low_latency,) * 3)

    actions = {action.key: action for action in route_owned_env_actions(profile)}
    assert not any(key.startswith("JASPER_USBSINK_") for key in actions)
    assert {action.action for action in actions.values()} == ({"set"} if low_latency else {"unset"})
    assert actions["JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES"].value == ("1536" if low_latency else "")

    plan = build_audio_runtime_plan(base_env=env, route_mode="solo")
    assert plan.to_dict()["route_profile"]["route_id"] == route_id
    # The coherent ring pair must not turn a shipped low-latency claim red.
    assert plan.route_policy_errors == ()


def test_the_route_identity_and_its_hash_carry_every_latency_input(tmp_path):
    config = tmp_path / "camilla.yml"
    config.write_text("filters: {}\n", encoding="utf-8")

    def plan(**inputs):
        return build_audio_runtime_plan(base_env=LOW_LATENCY, profile_id=APPLE_USB_C_DONGLE_ID, route_mode="solo",
                                        correction_config_path=str(config), **inputs)

    first = plan()
    identity = first.route_latency_identity()
    assert identity["dac_profile_id"] == APPLE_USB_C_DONGLE_ID
    assert identity["route_config_hash"] == first.route_config_hash
    assert identity["fanin_resampler_config"] == {
        "enabled": True,
        "lane": "usbsink",
        "target_frames": 512,
        "max_adjust_ppm": 500,
        "warmup_cushion_frames": 1536,
        "ring_frames": 4096,
    }
    assert identity["fanin_direct_config"] == {
        "lane": "usbsink",
        "source": "direct",
        "device": "hw:UAC2Gadget",
        "period_frames": 256,
        "min_buffer_frames": 768,
        "buffer_period_aligned": True,
    }
    assert identity["outputd_config"][OUTPUTD_DAC_BUFFER_KEY] == 256
    assert identity["uac2_gadget_attrs"]["c_sync"] == "async"

    shorter = plan(fanin_env={FANIN_USB_DIRECT_PERIOD_KEY: "128"})
    assert shorter.route_latency_identity()["fanin_direct_config"]["period_frames"] == 128
    config.write_text("filters:\n  peq:\n    type: Biquad\n", encoding="utf-8")
    retuned = plan()
    assert retuned.camilla_config_hash != first.camilla_config_hash
    assert len({first.route_config_hash, shorter.route_config_hash, retuned.route_config_hash}) == 3


@pytest.fixture
def system_plan(tmp_path):
    def build(**texts):
        for name, text in texts.items():
            (tmp_path / name).write_text(text, encoding="utf-8")
        return build_audio_runtime_plan_from_system(
            base_env_path=str(tmp_path / "base"),
            outputd_env_path=str(tmp_path / "outputd"),
            outputd_grouping_env_path=str(tmp_path / "grouping_outputd"),
            fanin_env_path=str(tmp_path / "fanin"),
            grouping_env_path=str(tmp_path / "grouping"),
            overrides_path=str(tmp_path / "overrides.json"),
            output_hardware_state_path=str(tmp_path / "output_hardware.json"),
        )

    return build


def test_system_plan_warns_and_uses_process_route_when_base_env_unreadable(monkeypatch, tmp_path, system_plan):
    """jasper-control must not silently downgrade /state on EACCES."""
    base = str(tmp_path / "base")
    monkeypatch.setattr(audio_plan, "read_env_file_state", lambda path: EnvFileState(
        path, {}, *(("unreadable", "PermissionError: [Errno 13]") if path == base else ("missing",))))
    monkeypatch.setenv(AUDIO_ROUTE_PROFILE_KEY, ROUTE_USB_LOW_LATENCY_48K)

    plan = system_plan()

    assert plan.route_profile.route_id == ROUTE_USB_LOW_LATENCY_48K
    assert any(base in warning for warning in plan.warnings)


def test_the_system_plan_reads_both_of_outputds_env_layers(system_plan):
    """A bonded member's marker lives in the SECOND file."""
    plan = system_plan(outputd="", grouping_outputd="JASPER_OUTPUTD_DAC_CONTENT_LANE=1\n")
    assert plan.transport_topology.name == TRANSPORT_DAC_CONTENT_RING
    assert plan.outputd_env.items() >= MEMBER_LANE.items()


def test_a_setting_is_never_attributed_to_the_grouping_env_layer():
    """PROVENANCE. The settings resolve from `outputd.env` alone, so a value the
    grouping layer happened to carry can never be reported as coming from the
    file an operator would go and edit."""
    alone, with_grouping = (
        build_audio_runtime_plan(
            profile_id=HIFIBERRY_DAC8X_ID, outputd_env={OUTPUTD_DAC_BUFFER_KEY: "256"},
            outputd_env_label="/var/lib/jasper/outputd.env", **layer).setting(OUTPUTD_DAC_BUFFER_KEY)
        for layer in ({}, {"grouping_outputd_env": {OUTPUTD_DAC_BUFFER_KEY: "999"}}))
    assert alone == with_grouping
    assert with_grouping.value == 256


def test_the_route_policy_names_a_wrong_device_and_the_bond(tmp_path):
    config = tmp_path / "camilla.yml"
    config.write_text(_graph("wrong_ring_capture", "wrong_ring_playback"), encoding="utf-8")
    capture, playback = build_audio_runtime_plan(
        base_env=LOW_LATENCY, route_mode="solo", correction_config_path=str(config)).route_policy_errors
    assert "wrong_ring_capture" in capture and "wrong_ring_playback" in playback

    # A bonded member has no CENTRAL ring, so the measured pair is unavailable.
    assert build_audio_runtime_plan(
        base_env=LOW_LATENCY, grouping_outputd_env=MEMBER_LANE,
    ).route_policy_reason_codes == (audio_plan.ROUTE_POLICY_BONDED_MEMBER,)


def test_audio_runtime_plan_import_does_not_load_runtime_contract():
    """The active-endpoint validator keeps its heavy imports lazy (ADR-0226)."""
    heavy = ("jasper.active_speaker.graph.proof.classify", "jasper.output.topology")
    result = subprocess.run(
        [sys.executable, "-c", "import sys, jasper.route.plan, jasper.route.observe; "
                               f"print([m for m in {heavy!r} if m in sys.modules])"],
        capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"


# --- what outputd is about to run, and what CamillaDSP holds -----------------


@pytest.mark.parametrize(("graph", "override", "ok"), [
    # The parked graph plays into a File sink: its 3 muted outputs are not a
    # 3-channel ring writer (#6113).
    (emit_active_speaker_parked_config(output_count=3), None, True),
    (None, {"value": "200", "created_at": "2026-07-02T00:00:00Z", "reason": "verified-floor"}, False),
], ids=["parked", "override-under-the-alsa-floor"])
def test_validate_outputd_env_reads_the_graph_and_the_override_store(tmp_path, graph, override, ok):
    statefile, store = _statefile(tmp_path, "primary", graph), tmp_path / "audio_runtime_overrides.json"
    (tmp_path / "jasper.env").write_text("", encoding="utf-8")
    (tmp_path / "outputd.env").write_text(
        f"{OUTPUTD_DAC_BUFFER_KEY}={override['value']}\n" if override else "", encoding="utf-8")
    if override:
        store.write_text(json.dumps({
            "kind": "jts_audio_runtime_overrides", "schema_version": 1,
            "overrides": {OUTPUTD_DAC_BUFFER_KEY: override}}), encoding="utf-8")

    accepted, lines = validate_outputd_env(
        base_env=str(tmp_path / "jasper.env"), outputd_env=str(tmp_path / "outputd.env"),
        camilla_statefile=str(statefile), camilla2_statefile=str(statefile), overrides=str(store))

    assert accepted is ok, lines
    # The refusal names the store and the entry to remove.
    for named in (str(store), override["created_at"], override["reason"]) if override else ():
        assert named in "\n".join(lines)


RING = _graph(playback=RING_ACTIVE_PLAYBACK_DEVICE)
PIPE = "devices:\n  capture:\n    type: Alsa\n    device: plug:jasper_capture\n" \
       "  playback:\n    type: File\n    device: /run/jasper-grouping/program.pipe\n"
PARKED = emit_active_speaker_parked_config(output_count=3)


@pytest.mark.parametrize(("primary", "crossover", "parked", "devices", "recognized"), [
    (RING, None, False, True, True),
    # A graph whose sink is not an output endpoint is evidence of no endpoint.
    (PIPE, None, False, True, False),
    # A reset box (#6113): camilla#1 is parked while camilla#2's install-seeded
    # statefile still names an old ring graph, which is not the live endpoint.
    (PARKED, RING, True, False, False),
    # A parked camilla#2 seed parks nothing: it is inert.
    (None, PARKED, False, True, False),
], ids=["ring", "pipe", "parked", "parked-crossover-seed"])
def test_endpoint_evidence_follows_the_primary_statefile(
        tmp_path, primary, crossover, parked, devices, recognized):
    evidence = output_endpoint_evidence_from_statefiles(
        _statefile(tmp_path, "primary", primary), _statefile(tmp_path, "crossover", crossover))
    assert (evidence.parked, evidence.devices is not None, evidence.endpoint_recognized) == (
        parked, devices, recognized)


def test_output_endpoint_evidence_preserves_missing_statefile_reason(tmp_path):
    evidence = output_endpoint_evidence_from_statefiles(tmp_path / "missing.yml")
    assert evidence.devices is None
    assert str(tmp_path / "missing.yml") in evidence.errors[0]


# --- who owns which half of the capture/playback pair ------------------------


def test_a_sink_that_owns_playback_keeps_the_capture_half_only():
    """Ring B is a different sink from the SNAPFIFO pipe: naming it on a
    grouped graph strands the bond, and dropping the capture half too would
    capture a device that nobody writes."""
    full = capture_kwargs_for_coupling()
    half = {"capture_device": RING_CAPTURE_DEVICE, "capture_format": full["capture_format"]}
    assert fc.capture_half(full) == half
    assert fc.capture_half({}) == {}

    for pipe, crosses in ((None, full), ("/run/snapfifo", half)):
        member = {"playback_pipe_path": pipe}
        assert apply_capture_precedence(member, full, member_kwargs=member) == {**member, **crosses}
        assert member == {"playback_pipe_path": pipe}
    assert full["playback_device"] == RING_PLAYBACK_DEVICE


# --- the dumb-member lane rule, over real configs ----------------------------


def _member(**fields) -> GroupingConfig:
    return GroupingConfig(**{
        "enabled": True, "role": "", "channel": "left", "bond_id": "b", "leader_addr": "", "buffer_ms": 400,
        "codec": "flac", "error": None, **fields})


_SOLO = _member(enabled=False, channel="stereo", bond_id="")
_LEADER = _member(role="leader")
_FOLLOWER = _member(role="follower", channel="right", leader_addr="jts.local")
_INVALID = _member(bond_id="", error="JASPER_GROUPING_BOND_ID is empty")


@pytest.mark.parametrize(("cfg", "active_endpoint", "flat_output_allowed", "armed", "reason"), [
    # Not a member, so never refused.
    (_SOLO, False, True, False, ""), (_SOLO, False, False, False, ""),
    (_INVALID, False, True, False, ""), (_INVALID, False, False, False, ""),
    (_LEADER, False, True, True, ""), (_FOLLOWER, False, True, True, ""),
    # An unsaved layout declares no speaker to send a flat program to.
    (_LEADER, False, False, False, LANE_REFUSED_FLAT_OUTPUT_DENIED),
    (_FOLLOWER, False, False, False, LANE_REFUSED_FLAT_OUTPUT_DENIED),
    (_LEADER, True, False, False, LANE_REFUSED_ACTIVE_ENDPOINT),
    (_FOLLOWER, True, False, False, LANE_REFUSED_ACTIVE_ENDPOINT),
])
def test_the_lane_arms_on_exactly_the_dumb_member_cells(cfg, active_endpoint, flat_output_allowed, armed, reason):
    """Reachable cells only: an active endpoint is a member on a roleful box,
    and no roleful contract permits a flat graph (the test below)."""
    if active_endpoint:
        assert is_active_member(cfg) and not flat_output_allowed
    inputs = {"active_endpoint": active_endpoint, "flat_output_allowed": flat_output_allowed}
    decision = member_lane_decision(cfg, **inputs)
    assert (decision.armed, decision.reason) == (armed, reason)
    assert fc.dac_content_lane_marker_armed(outputd_grouping_env(cfg, **inputs)) is armed


def test_only_a_normal_full_range_contract_permits_a_flat_graph():
    permitted = {
        name for name in dir(oc) if name.startswith("CONTRACT_") and oc.topology_allows_flat_dac_graph(
            oc.OutputContract(classification=getattr(oc, name), topology_configured=True, main_layout="stereo"))}
    assert permitted == {"CONTRACT_NORMAL_STEREO_FULL_RANGE", "CONTRACT_NORMAL_MONO_FULL_RANGE"}


# --- the transport shape ----------------------------------------------------


def test_transport_topology_for_shm_ring_names_both_ring_devices():
    """An undeclared box IS the ring (ADR-0100)."""
    topo = transport_topology_for_coupling().to_dict()
    assert (topo["name"], topo["outputd_content_source"]) == (COUPLING_SHM_RING, "shm_ring")
    # Spelled out: the ALSA configuration names the same devices.
    for hop, key, device in (("fanin_to_camilla", "camilla_capture_device", "jts_ring_capture"),
                             ("camilla_to_outputd", "camilla_playback_device", "jts_ring_playback")):
        assert (topo[hop]["transport"], topo[hop][key]) == ("shm_ring", device)
    # The shape names DEVICES, never a latency geometry: one answer for every
    # ring box cannot describe a per-box chunk and target.
    assert set(topo["camilla"]) == {"capture_resampler"}


def test_shm_ring_transport_reports_the_resolved_wire_not_a_literal(monkeypatch):
    monkeypatch.setattr(transport_coherence, "resolve_ring_wire", lambda topology=None: fc.RingWire(
        sample_format="S32_LE", ring_a_channels=2, ring_b_channels=6, period_frames=fc.RING_SLOT_FRAMES))
    topo = transport_topology_for_coupling().to_dict()
    assert [(topo[hop]["format"], topo[hop]["channels"]) for hop in ("fanin_to_camilla", "camilla_to_outputd")] == [
        ("S32_LE", 2), ("S32_LE", 6)]


def test_a_bonded_member_resolves_its_own_shape_and_declares_no_ring_b():
    topology, solo = (transport_topology_for_coupling(outputd_env=env) for env in (MEMBER_LANE, {}))
    assert (topology.name, topology.outputd_content_source) == (TRANSPORT_DAC_CONTENT_RING, "dac_content_ring")
    assert "camilla_playback_device" not in topology.camilla_to_outputd
    assert topology.camilla_to_outputd["path"] == DAC_CONTENT_RING_FILE
    assert topology.camilla_to_outputd["outputd_capture_pcm"] == DAC_CONTENT_RING_PCM
    # Fan-in serves Ring A here like anywhere else.
    assert topology.fanin_to_camilla["camilla_capture_device"] == solo.fanin_to_camilla["camilla_capture_device"]


@pytest.mark.parametrize(("outputd_env", "camilla", "named"), [
    ({}, {"capture_channels": 2, "playback_channels": 2}, ()),
    # The ring header's channel count is compared field by field at attach, so
    # a graph that declares another width fails the ioplug open.
    ({}, {"capture_channels": 2, "playback_channels": 6}, ("playback channels=2", "declares 6")),
    # A bonded member keeps Ring A checked and claims no post-DSP pair.
    (MEMBER_LANE, {}, ()),
    (MEMBER_LANE, {"capture_device": "jasper_content_capture"}, ("jasper_content_capture",)),
], ids=["agrees", "sheared-width", "bonded", "bonded-stranded"])
def test_coherence_names_the_one_end_that_disagrees(outputd_env, camilla, named):
    errors = transport_coherence_errors(outputd_env=outputd_env, camilla_devices={
        "capture_device": RING_CAPTURE_DEVICE, "playback_device": RING_PLAYBACK_DEVICE, **camilla})
    assert len(errors) == int(bool(named))
    assert all(text in errors[0] for text in named)


def test_topology_read_fails_soft_when_its_module_will_not_import(monkeypatch):
    monkeypatch.setitem(sys.modules, "jasper.output.topology", None)

    assert ring_readiness.load_topology_for_wire() is None


def test_a_shared_topology_reader_reads_once_and_changes_no_verdict(monkeypatch):
    """The pass-scoped saved-topology reader is an optimization, not a verdict."""
    armed = {"JASPER_OUTPUTD_ACTIVE_LANE": "1"}
    reads: list[int] = []
    # Built BEFORE the patch: the reader must look its loader up when it reads,
    # not capture the one that existed when it was made.
    read_saved_topology = ring_readiness.saved_topology_reader()
    for module in (transport_coherence, ring_readiness):
        monkeypatch.setattr(module, "load_topology_for_wire", lambda: reads.append(1))

    unshared = transport_coherence_errors(outputd_env=armed)
    assert len(reads) == 1

    reads.clear()
    assert transport_coherence_errors(outputd_env=armed, read_saved_topology=read_saved_topology) == unshared
    transport_topology_for_coupling(outputd_env=armed, read_saved_topology=read_saved_topology)
    assert len(reads) == 1
