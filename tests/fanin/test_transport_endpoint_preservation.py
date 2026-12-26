# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Graph composition preserves the resolved transport endpoint (see #2339)."""

from __future__ import annotations

from tests.active_speaker_fixtures import compile_applied_fixture, isolated_candidate_bank as isolated_candidate_bank


import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")
import yaml as yaml_parser

from jasper.active_speaker.state_paths import (
    BASELINE_PROFILE_STATE_ENV as STATE_PATH_ENV,
)
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.camilla.config_contract import (
    ACTIVE_OUTPUTD_PLAYBACK_DEVICE,
    DEFAULT_PLAYBACK_DEVICE,
    parse_camilla_devices_config,
)
from jasper.fanin.coupling import (
    DEFAULT_PLAYBACK_FORMAT,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_CAPTURE_DEVICE,
    RING_PLAYBACK_DEVICE,
)
from jasper.sound.profile import SimpleEq, SoundProfile, save_profile
from tests.sound_camilla_fixtures import FakeCamilla
from tests.transport_camilla_fixtures import RETIRED_ALOOP_CAPTURE_DEVICE


# --------------------------------------------------------------------------
# Boxes, graphs, payload readers.
# --------------------------------------------------------------------------


@pytest.fixture
def applied_box(tmp_path, monkeypatch):
    """A commissioned roleful box: ``(topology, applied)``, published where
    production reads them so the seams load them the way they do on a Pi."""
    from tests.active_speaker.tune.test_sound_graph_carrier import _real_active_applied_baseline

    topology, applied = _real_active_applied_baseline(tmp_path)
    topology_path = tmp_path / "output_topology.json"
    topology_path.write_text(json.dumps(topology.to_dict()), encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    state_path = tmp_path / "active_speaker_baseline_profile.json"
    state_path.write_text(json.dumps(applied), encoding="utf-8")
    monkeypatch.setenv(STATE_PATH_ENV, str(state_path))
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    from tests.active_speaker_fixtures import declare_applied_fixture
    declare_applied_fixture(monkeypatch, topology, applied, live_endpoint=True)
    return topology, applied


def _point_statefile_at(tmp_path: Path, monkeypatch, graph_text: str, *, name: str):
    """Publish ``graph_text`` and point the durable statefile at it."""
    graph = tmp_path / name
    graph.write_text(graph_text, encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {graph}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))
    return graph, statefile


def _graph_for(topology, applied, device: str | None) -> str:
    yaml, issues = compile_applied_fixture(
        topology, applied_profile=applied, playback_device=device
    )
    assert issues == [], issues
    assert yaml is not None
    return yaml


def _both_halves(yaml_text: str) -> tuple[str | None, str | None]:
    devices = parse_camilla_devices_config(yaml_text)
    return devices.get("capture_device"), devices.get("playback_device")


def _preference_filters(profile_path: Path):
    from jasper.sound.profile import build_sound_filter_slots, load_profile

    return build_sound_filter_slots(load_profile(profile_path))


# --------------------------------------------------------------------------
# 2. #2339 / #2337 — the deploy reconcile and the /sound/ + /sound/eq/ save.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("running", ["retired_aloop_lane", "already_current"])
async def test_reconcile_current_dsp_re_emits_through_the_live_endpoint(
    applied_box, tmp_path, monkeypatch, running,
):
    """THE #2339 REPRODUCTION: the statefile is on the ring graph rung 1
    published while the RUNNING CamillaDSP still has the pre-arm one.
    """
    from jasper.active_speaker.tune.apply.preference_eq import reconcile_current_dsp

    topology, applied = applied_box
    ring_graph = _graph_for(topology, applied, RING_ACTIVE_PLAYBACK_DEVICE)
    _point_statefile_at(tmp_path, monkeypatch, ring_graph, name="candidate.yml")

    config_dir = tmp_path / "configs"
    config_dir.mkdir(exist_ok=True)
    pre_arm = ring_graph.replace(
        RING_ACTIVE_PLAYBACK_DEVICE, ACTIVE_OUTPUTD_PLAYBACK_DEVICE
    ).replace(RING_CAPTURE_DEVICE, RETIRED_ALOOP_CAPTURE_DEVICE)
    assert pre_arm != ring_graph
    current = config_dir / "sound_current.yml"
    current.write_text(
        pre_arm if running == "retired_aloop_lane" else ring_graph, encoding="utf-8"
    )
    camilla = FakeCamilla(str(current))
    profile_path = tmp_path / "sound_profile.json"
    save_profile(SoundProfile(simple_eq=SimpleEq(bass_db=3.0)), profile_path)

    payload = await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: camilla,
    )

    assert (payload["status"], payload["carrier_kind"]) == ("reconciled", "active")
    emitted = Path(str(camilla.loaded_path)).read_text(encoding="utf-8")
    assert _both_halves(emitted) == (RING_CAPTURE_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE)
    expected, _ = compile_applied_fixture(
        topology,
        applied_profile=applied,
        preference_filters=_preference_filters(profile_path),
        playback_device=None,
    )
    assert emitted == expected


async def test_a_sound_save_preserves_the_boxs_endpoint(
    applied_box, tmp_path, monkeypatch,
):
    """A household EQ save changes the EQ, never the transport (#2337)."""
    from jasper.active_speaker.tune.apply.preference_eq import load_profile_config

    topology, applied = applied_box
    loaded_graph = _graph_for(topology, applied, RING_ACTIVE_PLAYBACK_DEVICE)
    _point_statefile_at(tmp_path, monkeypatch, loaded_graph, name="loaded.yml")
    config_dir = tmp_path / "configs"
    config_dir.mkdir(exist_ok=True)
    current = config_dir / "sound_current.yml"
    current.write_text(loaded_graph, encoding="utf-8")

    apply_state, out_path, _ = await load_profile_config(
        SoundProfile(simple_eq=SimpleEq(treble_db=4.5)),
        profile_path=tmp_path / "sound_profile.json",
        config_dir=config_dir,
        camilla_factory=lambda: FakeCamilla(str(current)),
        source="sound_apply",
        persist_profile=True,
    )

    assert apply_state.result == "success", apply_state.to_dict()
    emitted = Path(out_path).read_text(encoding="utf-8")
    assert "sound_simple_treble" in emitted
    assert _both_halves(emitted) == (RING_CAPTURE_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE)


# --------------------------------------------------------------------------
# 3. The drift check that binds Layer A to the applied snapshot.
# --------------------------------------------------------------------------


def _layer_a_binding(topology, applied, text: str, tmp_path: Path) -> dict:
    from jasper.active_speaker.tune.apply.status import _applied_layer_a_binding

    # No statefile is staged on purpose: this check reads the graph it was
    # HANDED, and nothing else.
    graph = tmp_path / "handed.yml"
    graph.write_text(text, encoding="utf-8")
    return _applied_layer_a_binding(
        topology, applied_profile=applied, active_config_path=str(graph),
    )


@pytest.mark.parametrize(
    "mutation, status",
    [
        ("none", "current"),
        ("camilla_readback", "current"),
        ("crossover_drift", "mismatch"),
        ("forbidden_playback_lane", "unverifiable"),
    ],
)
async def test_the_layer_a_binding_judges_crossover_never_the_transport(
    applied_box, tmp_path, mutation, status,
):
    """Arming a box is not crossover drift and must not block room correction."""
    topology, applied = applied_box
    ring_graph = _graph_for(topology, applied, RING_ACTIVE_PLAYBACK_DEVICE)
    text = ring_graph
    if mutation == "camilla_readback":
        text = yaml_parser.safe_dump(yaml_parser.safe_load(ring_graph), sort_keys=False)
        assert "# Source:" not in text, "the round trip should drop our comments"
        assert _both_halves(text)[1] == RING_ACTIVE_PLAYBACK_DEVICE
    elif mutation == "crossover_drift":
        text = ring_graph.replace("freq: 2500.0000", "freq: 2200.0000", 1)
    elif mutation == "forbidden_playback_lane":
        text = ring_graph.replace(RING_ACTIVE_PLAYBACK_DEVICE, RING_PLAYBACK_DEVICE)
    assert (text != ring_graph) is (mutation != "none")

    binding = _layer_a_binding(topology, applied, text, tmp_path)

    assert binding["status"] == status, binding
    assert binding["matches"] is (status == "current")
    if status == "unverifiable":
        assert binding["expected_fingerprint"] is None
        # The emitter really does refuse this device, so the degradation is
        # routed rather than hypothesised.
        with pytest.raises(ActiveSpeakerConfigError):
            compile_applied_fixture(
                topology, applied_profile=applied, playback_device=RING_PLAYBACK_DEVICE
            )


async def test_the_drift_check_includes_the_transport_axis(
    applied_box, tmp_path, monkeypatch,
):
    topology, applied = applied_box
    graph = _graph_for(topology, applied, RING_ACTIVE_PLAYBACK_DEVICE)
    changed = graph.replace(RING_ACTIVE_PLAYBACK_DEVICE, DEFAULT_PLAYBACK_DEVICE)
    assert _layer_a_binding(topology, applied, graph, tmp_path)["matches"] is True
    assert _layer_a_binding(topology, applied, changed, tmp_path)["matches"] is False


# --------------------------------------------------------------------------
# 4. The seams that must route through the one derivation.
# --------------------------------------------------------------------------


def test_measurement_declaration_requires_a_playback_endpoint():
    from jasper.active_speaker.tune.compile import MeasurementGraphProfile

    device_field = next(field for field in dataclasses.fields(MeasurementGraphProfile)
                        if field.name == "playback_device")
    assert device_field.default is device_field.default_factory is dataclasses.MISSING


async def test_sound_carrier_forwards_the_derived_endpoint(applied_box):
    from jasper.active_speaker.tune.apply.carrier import _compile_active_baseline_with_eq

    result = _compile_active_baseline_with_eq(SoundProfile(enabled=False))
    assert _both_halves(result.yaml) == (RING_CAPTURE_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE)


async def test_every_ring_pcm_shares_one_capture_transport():
    """Ring A is the source for EVERY ring sink, so a ring emit's pair is
    coherent whichever member it names (ADR-0100)."""
    from jasper.active_speaker.graph.emit.devices import capture_device_for_playback
    from jasper.fanin.coupling import RING_PCM_DEVICES

    assert RING_PLAYBACK_DEVICE in RING_PCM_DEVICES
    assert RING_PLAYBACK_DEVICE != RING_ACTIVE_PLAYBACK_DEVICE
    for member in RING_PCM_DEVICES:
        assert capture_device_for_playback(member) == RING_CAPTURE_DEVICE, member


# --------------------------------------------------------------------------
# 5. The hearing-safety evidence, made mechanical (#2412): moving a graph onto the
# ring changes the TRANSPORT and touches no protection.
# --------------------------------------------------------------------------


def _leaf_paths(node, prefix: str = "") -> dict[str, Any]:
    """Flatten a parsed YAML document to ``{dotted.path: scalar}``."""
    out: dict[str, Any] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            out.update(_leaf_paths(value, f"{prefix}{key}."))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            out.update(_leaf_paths(value, f"{prefix}{index}."))
    else:
        out[prefix.rstrip(".")] = node
    return out


async def test_the_ring_emit_changes_the_transport_and_nothing_else(applied_box):
    """Only transport device/geometry fields may change; hearing and graph fields stay."""
    from jasper.fanin.coupling import (
        RING_CAMILLA_CHUNKSIZE,
        RING_CAMILLA_ENABLE_RATE_ADJUST,
        RING_CAMILLA_QUEUELIMIT,
        RING_CAMILLA_TARGET_LEVEL,
    )

    from jasper.fanin.coupling import RING_WIRE_FORMAT_WIDE

    wire = RING_WIRE_FORMAT_WIDE
    flat = {
        lane: _leaf_paths(yaml_parser.safe_load(_graph_for(*applied_box, sink)))
        for lane, sink in (
            ("aloop", ACTIVE_OUTPUTD_PLAYBACK_DEVICE),
            ("ring", RING_ACTIVE_PLAYBACK_DEVICE),
        )
    }
    aloop, ring = flat["aloop"], flat["ring"]
    assert len(aloop) > 50, "the graph got small; this bound stopped meaning much"

    changed = {p for p in set(aloop) | set(ring) if aloop.get(p) != ring.get(p)}
    formats = {"devices.capture.format", "devices.playback.format"}
    always_move = {
        "devices.playback.device",
        "devices.chunksize",
        "devices.target_level",
        "devices.queuelimit",
        "devices.enable_rate_adjust",
    }
    assert changed <= always_move | formats, changed - (always_move | formats)
    assert always_move <= changed, always_move - changed
    # The capture device is NOT among them: Ring A is the only fan-in →
    # CamillaDSP transport (ADR-0100), so the source does not depend on the sink.
    assert "devices.capture.device" not in changed
    # The format pair moves on exactly the wire where the ring's answer differs
    # from the emitter's non-ring default, never on the other.
    assert (formats <= changed) is (wire != DEFAULT_PLAYBACK_FORMAT), (wire, changed)

    # ...and the direction of each, every expectation from its owning constant.
    assert aloop["devices.capture.device"] == RING_CAPTURE_DEVICE
    assert ring["devices.capture.device"] == RING_CAPTURE_DEVICE
    assert ring["devices.capture.format"] == ring["devices.playback.format"] == wire
    assert ring["devices.chunksize"] == RING_CAMILLA_CHUNKSIZE
    assert ring["devices.target_level"] == RING_CAMILLA_TARGET_LEVEL
    assert ring["devices.queuelimit"] == RING_CAMILLA_QUEUELIMIT
    assert ring["devices.enable_rate_adjust"] is RING_CAMILLA_ENABLE_RATE_ADJUST
    # The ceiling is in the diff's complement, and named anyway because it is the
    # one value a hearing panel looks for by eye.
    assert ring["devices.volume_limit"] == aloop["devices.volume_limit"] == 0.0
