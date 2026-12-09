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
from jasper.active_speaker.profile import ActiveSpeakerConfigError
from jasper.dsp_control.camilla_config_contract import (
    ACTIVE_OUTPUTD_PLAYBACK_DEVICE,
    DEFAULT_PLAYBACK_DEVICE,
    parse_camilla_devices_config,
)
from jasper.dsp_control.fanin_coupling import (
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
    from tests.test_sound_graph_carrier import _real_active_applied_baseline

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


@pytest.fixture
def commissioning_box():
    """The roleful bench shape the commissioning emitter is driven with."""
    from tests.test_ring_active_endpoint import _active_topology, _mono_two_way_preset

    return _active_topology("mono", "active_2_way"), _mono_two_way_preset()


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


def _codes(payload: dict) -> set[str]:
    return {issue.get("code") for issue in payload.get("issues") or []}


def _issue(payload: dict, code: str) -> dict:
    return next(i for i in payload["issues"] if i.get("code") == code)


# --------------------------------------------------------------------------
# 2. #2339 / #2337 — the deploy reconcile and the /sound/ + /sound/eq/ save.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("running", ["retired_aloop_lane", "already_current"])
async def test_reconcile_current_dsp_re_emits_through_the_live_endpoint(
    applied_box, tmp_path, monkeypatch, running,
):
    """THE #2339 REPRODUCTION: the statefile is on the ring graph rung 1
    published while the RUNNING CamillaDSP still has the pre-arm one.

    Nothing in rungs 1-2 reloads Camilla, so that lag is the normal mid-ladder
    state jts3 was clobbered in. ``already_current`` is the other direction:
    the deploy still refreshes the artifact and must change nothing else.
    """
    from jasper.sound.runtime import reconcile_current_dsp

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
    """A household EQ save changes the EQ, never the transport (#2337).

    ``/sound/eq/`` and ``/sound/speaker/`` both land on ``load_profile_config``; pre-fix
    a taste-EQ save disarmed the box and the reconcilers converged it to
    loopback."""
    from jasper.sound.runtime import load_profile_config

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


def _layer_a_binding(topology, applied, text: str) -> dict:
    from jasper.active_speaker.setup_status import _applied_layer_a_binding

    # No statefile is staged on purpose: this check reads the graph it was
    # HANDED, and nothing else.
    return _applied_layer_a_binding(
        topology,
        applied_profile=applied,
        active_config_path=None,
        active_config_text=text,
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
    applied_box, mutation, status,
):
    """Arming a box is not crossover drift and must not block room correction.

    ``camilla_readback`` is what the applying surface actually hands this check
    (``get_active_config_raw()``: comments dropped, scalars re-rendered);
    ``crossover_drift`` moves a REFERENCED post-split filter, inside the
    projection the fingerprint binds, so the check is not merely inert.
    """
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

    binding = _layer_a_binding(topology, applied, text)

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
    assert _layer_a_binding(topology, applied, graph)["matches"] is True
    assert _layer_a_binding(topology, applied, changed)["matches"] is False


# --------------------------------------------------------------------------
# 4. The seams that must route through the one derivation.
# --------------------------------------------------------------------------


def test_measurement_declaration_requires_a_playback_endpoint():
    from jasper.active_speaker.measurement_emit import MeasurementGraphProfile

    device_field = next(field for field in dataclasses.fields(MeasurementGraphProfile)
                        if field.name == "playback_device")
    assert device_field.default is device_field.default_factory is dataclasses.MISSING


async def test_sound_carrier_forwards_the_derived_endpoint(applied_box):
    from jasper.sound.graph_carrier import _compile_active_baseline_with_eq

    result = _compile_active_baseline_with_eq(SoundProfile(enabled=False))
    assert _both_halves(result.yaml) == (RING_CAPTURE_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE)


# --------------------------------------------------------------------------
# 5. #2344 / #2412 — the commissioning emitter's graphs on an armed box.
#
# The safety property is the PAIR: the sink is the ring the caller asked for AND
# the source is Ring A.
# --------------------------------------------------------------------------


def _recorded_commissioning_emit(monkeypatch) -> list[dict]:
    """Record every commissioning-emitter call as ``{"preset", "kwargs"}`` and
    pass it through. The preset recorded is the BOUND one: staging binds it to
    the topology, which relabels the outputs."""
    from jasper.active_speaker import camilla_yaml, staging

    calls: list[dict] = []
    real = camilla_yaml.emit_active_speaker_commissioning_config

    def recording(preset_arg, **kwargs):
        calls.append({"preset": preset_arg, "kwargs": dict(kwargs)})
        return real(preset_arg, **kwargs)

    monkeypatch.setattr(staging, "emit_active_speaker_commissioning_config", recording)
    return calls


def _blockers(payload: dict) -> list[dict]:
    return [i for i in payload.get("issues") or [] if i.get("severity") == "blocker"]


def _anchor_yaml(topology, preset, out_dir, device) -> str:
    """Stage the durable boot anchor at ``device``; return the emitted YAML."""
    from jasper.active_speaker.staging import stage_protected_startup_config

    payload = stage_protected_startup_config(
        topology,
        preset=preset,
        playback_device=device,
        config_dir=out_dir,
        # Pinned to tmp_path like every other call site: the default is the real
        # `/var/lib/jasper/active_speaker_staged_config.json`, so omitting it
        # makes a Pi-side run overwrite a live speaker's staged metadata.
        metadata_path=out_dir / "staged_metadata.json",
        run_config_check=False,
    )
    assert payload["status"] == "staged" and not _blockers(payload), payload
    # The audible emit's transport refusal never reaches the anchor: a speaker
    # that cannot refresh its own boot config is a worse failure than the one
    # #2412 fixed, so the retired rung is asserted absent at every call site.
    assert "commissioning_ring_transport_unsupported" not in _codes(payload), payload
    return Path(payload["config"]["path"]).read_text(encoding="utf-8")


async def test_every_ring_pcm_shares_one_capture_transport():
    """Ring A is the source for EVERY ring sink, so a ring emit's pair is
    coherent whichever member it names (ADR-0100)."""
    from jasper.active_speaker.camilla_yaml import capture_device_for_playback
    from jasper.dsp_control.fanin_coupling import RING_PCM_DEVICES

    assert RING_PLAYBACK_DEVICE in RING_PCM_DEVICES
    assert RING_PLAYBACK_DEVICE != RING_ACTIVE_PLAYBACK_DEVICE
    for member in RING_PCM_DEVICES:
        assert capture_device_for_playback(member) == RING_CAPTURE_DEVICE, member


# --------------------------------------------------------------------------
# 7. THE BOOT ANCHOR'S DEVICE BLOCK (#2364).
#
# `stage_protected_startup_config` forwarded only the device NAME, so a box
# re-staged at the ACTIVE ring got a ring sink over `plug:jasper_capture` — the
# tap fan-in STOPS feeding under `shm_ring` — with the loopback chunk/target/
# queue geometry, in the artifact it BOOTS from, and nothing downstream
# inspected it. It now routes through `active_emit_devices`, the derivation the
# recomposer already reads.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("route", ["marker", "explicit"])
async def test_boot_anchor_derives_the_ring_device_block(
    commissioning_box, tmp_path, monkeypatch, route,
):
    """On an armed box the anchor is NOT refused, and every half of its device
    contract is the ring's — each value asserted against its OWNER, since a
    literal would pass against a graph that had drifted from what fan-in
    declares. Both routes: the production marker and an explicit override."""
    from jasper.active_speaker.camilla_yaml import active_emit_devices
    from jasper.dsp_control.fanin_coupling import (
        RING_CAMILLA_CHUNKSIZE,
        RING_CAMILLA_ENABLE_RATE_ADJUST,
        RING_CAMILLA_QUEUELIMIT,
        RING_CAMILLA_TARGET_LEVEL,
        resolve_ring_wire,
    )

    topology, preset = commissioning_box
    monkeypatch.setattr(
        "jasper.dsp_control.fanin_coupling.ring_active_endpoint_armed", lambda env=None: True
    )
    yaml = _anchor_yaml(
        topology,
        preset,
        tmp_path / route,
        RING_ACTIVE_PLAYBACK_DEVICE if route == "explicit" else None,
    )
    wire = resolve_ring_wire(topology).sample_format

    assert (
        active_emit_devices(RING_ACTIVE_PLAYBACK_DEVICE, topology=topology).capture_device
        == RING_CAPTURE_DEVICE
    )
    assert f'device: "{RING_CAPTURE_DEVICE}"' in yaml
    assert f'device: "{RING_ACTIVE_PLAYBACK_DEVICE}"' in yaml
    # Both ends of one wire: the three rings share one format, so a graph
    # carrying two is a sheared attach waiting at the arm.
    assert yaml.count(f"format: {wire}") == 2, yaml
    assert f"chunksize: {RING_CAMILLA_CHUNKSIZE}" in yaml
    assert f"target_level: {RING_CAMILLA_TARGET_LEVEL}" in yaml
    assert f"queuelimit: {RING_CAMILLA_QUEUELIMIT}" in yaml
    assert f"enable_rate_adjust: {str(RING_CAMILLA_ENABLE_RATE_ADJUST).lower()}" in yaml
    # The tap is GONE, not merely outnumbered.
    assert "plug:jasper_capture" not in yaml, yaml


@pytest.mark.parametrize(
    "device",
    [ACTIVE_OUTPUTD_PLAYBACK_DEVICE, "hw:CARD=Lab,DEV=0"],
    ids=["aloop_active_lane", "lab_override"],
)
async def test_the_derived_device_block_is_byte_identical_off_the_ring(
    commissioning_box, tmp_path, monkeypatch, device,
):
    """Off the ring the derived block reproduces the PRE-CHANGE bytes exactly.

    The blast-radius bound for #2364 and #2412 Wave 1, proven by REPLAYING the
    emit staging just made minus the device kwargs — literally the pre-change
    call shape, with the defaults re-read from the emitter's own signature
    rather than hand-copied into a table that would rot.
    """
    from jasper.active_speaker.camilla_yaml import emit_active_speaker_commissioning_config
    from jasper.active_speaker.camilla_yaml.devices import ActiveEmitDevices

    device_fields = {f.name for f in dataclasses.fields(ActiveEmitDevices)}
    assert device_fields, "ActiveEmitDevices lost its fields; this test is vacuous"
    topology, preset = commissioning_box
    emits = _recorded_commissioning_emit(monkeypatch)
    derived = _anchor_yaml(topology, preset, tmp_path / "derived", device)

    assert len(emits) == 1, "staging never reached the emitter; this proves nothing"
    replay = {
        key: value
        for key, value in emits[0]["kwargs"].items()
        if key not in device_fields
    }
    replay["out_path"] = tmp_path / "replay.yml"
    assert derived == emit_active_speaker_commissioning_config(
        emits[0]["preset"], **replay
    ), "the derived device block changed a NON-ring boot anchor emit"


# --------------------------------------------------------------------------
# 9. #2412 Wave 5 — the hearing-safety evidence, made mechanical.
#
# No production change. These turn the design's §1.6 argument — "moving
# commissioning onto the ring changes the TRANSPORT and touches no protection" —
# into assertions the suite re-runs.
# --------------------------------------------------------------------------


def _leaf_paths(node, prefix: str = "") -> dict[str, Any]:
    """Flatten a parsed YAML document to ``{dotted.path: scalar}``.

    Over the PARSED document: comments, key order and quoting style are not part
    of the contract, and a text diff would report all three as changes while
    missing a value that moved between two equivalent spellings.
    """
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


async def test_the_ring_emit_changes_the_transport_and_nothing_else(
    commissioning_box, tmp_path,
):
    """Only transport device/geometry fields may change; hearing and graph fields stay."""
    from jasper.dsp_control.fanin_coupling import (
        RING_CAMILLA_CHUNKSIZE,
        RING_CAMILLA_ENABLE_RATE_ADJUST,
        RING_CAMILLA_QUEUELIMIT,
        RING_CAMILLA_TARGET_LEVEL,
    )

    from jasper.dsp_control.fanin_coupling import RING_WIRE_FORMAT_WIDE

    wire = RING_WIRE_FORMAT_WIDE
    topology, preset = commissioning_box
    flat = {
        lane: _leaf_paths(
            yaml_parser.safe_load(
                _anchor_yaml(topology, preset, tmp_path / lane, sink)
            )
        )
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
