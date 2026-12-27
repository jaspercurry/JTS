# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The leader is its own receiver: camilla#1 bakes the program, camilla#2 is the crossover."""
from __future__ import annotations

from jasper.platform import atomic_io
from jasper.output import topology_store as output_topology_mod
from tests.active_speaker_fixtures import declared_profile_fixture, valid_camilla_config as _valid_config

from tests.active_speaker_fixtures import compile_applied_fixture, isolated_candidate_bank as isolated_candidate_bank
from tests.multiroom_reconcile_fixtures import _FakeCamilla


import asyncio
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")
import yaml

import jasper.active_speaker.declaration.crossover_preview as crossover_preview_mod
import jasper.active_speaker.tune.applied as baseline_profile_mod
import jasper.active_speaker.declaration.draft as design_draft_mod
from jasper.active_speaker.graph.proof import dynamic_bass
from jasper.active_speaker.tune.apply import select as apply_select
from jasper.active_speaker.graph.proof import verdict as proof_verdict
import jasper.camilla.apply as dsp_apply_mod
import jasper.sound.profile as sound_profile_mod
import jasper.sound.settings as sound_settings_mod
from jasper.multiroom import active_leader_config as alc
from jasper.multiroom import follower_config as fc
from jasper.multiroom import role_stash
from jasper.grouping.config import GroupingConfig
from jasper.sound.profile import SoundProfile
from tests.bass_extension.test_bass_extension_dynamic import _descriptor

# The same evidence shape that the solo apply and the follower use.
from tests.active_speaker.tune.test_baseline_profile import _draft, _dac8x_topology
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.output.topology import OutputTopologyError


@pytest.fixture(autouse=True)
def _stable_live_graph_authority(monkeypatch):
    async def prove(
        cam,
        *,
        expected_config_path,
        expected_classification,
        **_kwargs,
    ):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        assert await cam.get_config_file_path() == str(expected_config_path)
        assert expected_classification in {
            proof_verdict.GRAPH_PROGRAM_BAKE_PIPE,
            proof_verdict.GRAPH_APPROVED_ACTIVE_RUNTIME,
        }
        return proof_verdict.GraphSafety(
            classification=expected_classification,
            allowed=True,
            config_path=str(expected_config_path),
        )

    monkeypatch.setattr(fc, "prove_live_bass_extension_graph", prove)


def _cfg(channel: str = "left", trim_db: float = 0.0) -> GroupingConfig:
    return GroupingConfig(
        enabled=True,
        role="leader",
        channel=channel,
        bond_id="bond1",
        leader_addr="",
        buffer_ms=400,
        codec="flac",
        trim_db=trim_db,
        error=None,
    )


def _patch_evidence(monkeypatch, tmp_path, topology, draft, preview):
    from tests.active_speaker_fixtures import declared_graph_fixture

    monkeypatch.setattr("jasper.active_speaker.tune.compile.load_tuning_declaration",
                        lambda topology: declared_graph_fixture(topology, draft)[0])
    monkeypatch.setattr(
        output_topology_mod, "load_output_topology_strict", lambda *a, **k: topology
    )
    monkeypatch.setattr(design_draft_mod, "load_design_draft", lambda *a, **k: draft)
    monkeypatch.setattr(
        crossover_preview_mod, "build_crossover_preview", lambda *a, **k: preview
    )
    monkeypatch.setattr(
        alc, "CROSSOVER_CONFIG_PATH", str(tmp_path / "grouping_active_leader_crossover.yml")
    )
    monkeypatch.setattr(alc, "CROSSOVER_STATE_PATH", str(tmp_path / "crossover_state.json"))
    monkeypatch.setattr(
        alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "grouping_active_leader_bake.yml")
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    # A flat profile, whose File/pipe bake the verifier exempts.
    monkeypatch.setattr(
        sound_profile_mod, "load_profile", lambda *a, **k: SoundProfile(enabled=False)
    )
    monkeypatch.setattr(
        sound_settings_mod, "load_sound_settings", lambda *a, **k: object()
    )
    monkeypatch.setattr(sound_settings_mod, "output_trim_db", lambda *a, **k: 0.0)
    # A dev machine has no snapserver/snapclient, and the precheck fails closed without them.
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


def _fake_apply_dsp_config():
    async def _apply(*, load_config, candidate_path, **_kw):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        await load_config(str(candidate_path))
        return SimpleNamespace(to_dict=lambda: {"result": "applied"})

    return _apply


def test_precheck_emits_reproves_both_configs(monkeypatch, tmp_path) -> None:
    from jasper.route.grouping_ring import (
        GROUPING_RING_FORMAT,
        GROUPING_RING_PCM,
    )
    from jasper.grouping.snapfifo import SNAPFIFO

    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)

    bake_path, crossover_path = asyncio.run(
        alc.precheck_active_leader(_cfg("left"), validate=_valid_config)
    )

    assert bake_path == alc.LEADER_BAKE_CONFIG_PATH
    assert crossover_path == alc.CROSSOVER_CONFIG_PATH

    # camilla#2, the driver domain.
    crossover_yaml = Path(crossover_path).read_text(encoding="utf-8")
    assert "emit_active_speaker_driver_domain_config" in crossover_yaml
    assert "# program_channel=left" in crossover_yaml
    # Both halves: a wrong format on the raw ring PCM fails when it opens.
    leader_capture = yaml.safe_load(crossover_yaml)["devices"]["capture"]
    assert leader_capture["device"] == GROUPING_RING_PCM
    assert leader_capture["format"] == GROUPING_RING_FORMAT
    assert "active_baseline_headroom" not in crossover_yaml  # the leader bakes B/C

    # camilla#1, the program bake: no Layer A.
    bake_doc = yaml.safe_load(Path(bake_path).read_text(encoding="utf-8"))
    assert bake_doc["devices"]["playback"]["type"] == "File"
    assert bake_doc["devices"]["playback"]["filename"] == SNAPFIFO
    assert bake_doc["devices"]["enable_rate_adjust"] is False
    assert not any(
        n.startswith("split_active_") for n in bake_doc.get("mixers", {})
    )
    # The non-root web service reads both.
    assert {Path(path).stat().st_mode & 0o777 for path in (bake_path, crossover_path)} == {0o640}


def test_leader_bake_captures_ring_a_and_keeps_the_snapfifo_sink(
    monkeypatch, tmp_path
) -> None:
    """camilla#1 makes the audio of the whole bond: with a wrong capture the group is silent
    while every daemon is healthy."""
    from jasper.fanin.coupling import RING_CAPTURE_DEVICE
    from jasper.active_speaker.graph.ring_wire import resolve_ring_wire
    from jasper.grouping.snapfifo import SNAPFIFO

    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)

    asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))

    bake = yaml.safe_load(
        Path(alc.LEADER_BAKE_CONFIG_PATH).read_text(encoding="utf-8")
    )
    assert bake["devices"]["capture"]["device"] == RING_CAPTURE_DEVICE
    assert bake["devices"]["capture"]["format"] == resolve_ring_wire().sample_format
    # The sink stays the pipe that snapserver reads. The resolver's playback half would point
    # camilla#1 at Ring B and strand the leader.
    assert bake["devices"]["playback"]["type"] == "File"
    assert bake["devices"]["playback"]["filename"] == SNAPFIFO
    assert bake["devices"]["enable_rate_adjust"] is False


def test_precheck_fails_closed_on_a_corrupt_topology(monkeypatch, tmp_path) -> None:
    """An unreadable topology.json is what a filesystem loss leaves."""

    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)


    def _boom(*a, **k):
        raise OutputTopologyError("topology.json corrupt")

    monkeypatch.setattr(output_topology_mod, "load_output_topology_strict", _boom)

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))

    assert exc.value.reason == "topology_unreadable"
    assert not Path(alc.LEADER_BAKE_CONFIG_PATH).exists()
    assert not Path(alc.CROSSOVER_CONFIG_PATH).exists()


@pytest.mark.parametrize("record", [b"\xff\xfe\x80", b"{cut off"])
def test_a_damaged_applied_record_does_not_pair_on_the_declared_tune(monkeypatch, tmp_path, record) -> None:
    """The declared tune has none of the measured trims, so it can play a driver louder."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, build_crossover_preview(draft))
    (tmp_path / "baseline.json").write_bytes(record)
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(tmp_path / "baseline.json"))
    Path(alc.CROSSOVER_CONFIG_PATH).write_text("the paired graph")

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))

    assert (exc.value.reason, exc.value.issues) == ("baseline_not_ready", ("grouping_applied_record_unreadable",))
    assert Path(alc.CROSSOVER_CONFIG_PATH).read_text() == "the paired graph"


def test_precheck_threads_pair_trim_into_leader_crossover(
    monkeypatch, tmp_path,
) -> None:
    """The leader plays through camilla#2, so the pair trim belongs there."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(tmp_path / "baseline.json"))
    assert baseline_profile_mod.load_applied_baseline_profile_state() is None

    asyncio.run(alc.precheck_active_leader(_cfg("left", trim_db=-4.0), validate=_valid_config))

    crossover_yaml = Path(alc.CROSSOVER_CONFIG_PATH).read_text(encoding="utf-8")
    assert yaml.safe_load(crossover_yaml)["filters"]["pair_balance_trim"]["parameters"]["gain"] == -4.0
    assert not (tmp_path / "campaigns").exists()
    assert not (tmp_path / "sessions").exists()


def test_precheck_refuses_uncommissioned_box_no_emit(monkeypatch, tmp_path) -> None:
    topology = _dac8x_topology()
    draft = _draft(topology)
    for driver in draft["driver_research"]["drivers"]:
        driver.pop("recommended_highpass_hz", None)
    draft = design_draft_mod.design_draft_view(draft)
    monkeypatch.setattr(output_topology_mod, "load_output_topology_strict", lambda: topology)
    monkeypatch.setattr(design_draft_mod, "load_design_draft", lambda **kwargs: draft)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(tmp_path / "baseline.json"))
    monkeypatch.setattr(alc, "CROSSOVER_CONFIG_PATH", str(tmp_path / "crossover.yml"))
    monkeypatch.setattr(alc, "CROSSOVER_STATE_PATH", str(tmp_path / "crossover.json"))
    monkeypatch.setattr(alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "bake.yml"))

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "baseline_not_ready"
    assert "tweeter:required_highpass_missing" in exc.value.issues
    assert not Path(alc.LEADER_BAKE_CONFIG_PATH).exists()
    assert not Path(alc.CROSSOVER_CONFIG_PATH).exists()


@pytest.mark.parametrize("role", ["leader", "follower"])
@pytest.mark.parametrize("stage", [None, "dynamic_bass", "blend", "headroom"])
def test_pair_preserves_applied_tune_without_old_measurements(
    monkeypatch, tmp_path, role, stage,
):
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    applied = declared_profile_fixture(
        topology, design_draft=draft,
        write=True,
         config_path=tmp_path / "solo.yml",
    )
    applied["status"] = "applied"
    applied["source"].pop("measured_candidate_fingerprint")
    applied.pop("candidate_artifact_path")
    snapshot = applied["recomposition_snapshot"]
    if stage == "dynamic_bass":
        snapshot["bass_extension"] = _descriptor().payload()
    snapshot["linearization"] = {
        "woofer": [{"biquad_type": "Peaking", "freq": 910.0, "q": 1.23, "gain": -7.0}],
        "tweeter": [{"biquad_type": "Highshelf", "freq": 8500.0, "q": 0.707, "gain": 8.0}],
    }
    snapshot["corrections"]["woofer"]["delay_ms"] = 0.11
    snapshot["corrections"]["tweeter"]["gain_db"] = -10.8
    if stage == "blend":
        snapshot["blend_correction"] = [
            {"biquad_type": "Peaking", "freq": 2500.0, "q": 1.0, "gain": -2.0},
        ]
    if stage == "headroom":
        snapshot["corrections"]["tweeter"]["gain_db"] = 0.0
    from tests.active_speaker_fixtures import declare_applied_fixture
    declare_applied_fixture(monkeypatch, topology, applied)
    solo, issues = compile_applied_fixture(
        topology, applied_profile=applied,
    )
    assert not issues
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setattr(baseline_profile_mod, "load_applied_baseline_profile_state", lambda: applied)
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_STATE_PATH", str(tmp_path / "follower.json"))
    precheck = alc.precheck_active_leader if role == "leader" else fc.precheck_active_follower
    if stage in ("blend", "headroom"):
        error_type = alc.ActiveLeaderError if role == "leader" else fc.ActiveFollowerError
        with pytest.raises(error_type) as exc:
            asyncio.run(precheck(replace(_cfg("right", -4.0), role=role), validate=_valid_config))
        assert exc.value.reason == "baseline_not_ready"
        assert not Path(alc.LEADER_BAKE_CONFIG_PATH).exists()
        assert not Path(alc.CROSSOVER_CONFIG_PATH).exists()
        assert not Path(fc.FOLLOWER_CONFIG_PATH).exists()
        return
    asyncio.run(precheck(replace(_cfg("right", -4.0), role=role), validate=_valid_config))
    path = alc.CROSSOVER_CONFIG_PATH if role == "leader" else fc.FOLLOWER_CONFIG_PATH
    paired = yaml.safe_load(Path(path).read_text())
    original = yaml.safe_load(solo)
    assert paired["pipeline"][2:] == original["pipeline"][1:]
    assert {k: v for k, v in paired["filters"].items() if k != "pair_balance_trim"} == {
        k: v for k, v in original["filters"].items() if k != "active_baseline_headroom"
    }
    assert paired["filters"]["pair_balance_trim"]["parameters"]["gain"] == -4.0
    assert paired["devices"]["volume_limit"] == 0.0
    assert paired["devices"]["capture"]["device"] == "jts_ring_grouping"
    assert paired["mixers"]["channel_select"]["mapping"][0]["sources"][0]["channel"] == 1


def test_precheck_refuses_unprovable_crossover_graph(monkeypatch, tmp_path) -> None:
    """No bond without a proven crossover: a full-range graph must never reach the tweeter."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    import jasper.active_speaker.graph.emit.pipeline as emit_pipeline

    original = emit_pipeline._driver_baseline_filter_chain

    def omit_woofer_crossover(preset, role, *args, **kwargs):
        names = original(preset, role, *args, **kwargs)
        if role == "woofer":
            return [name for name in names if not name.endswith("_lp")]
        return names

    monkeypatch.setattr(
        emit_pipeline, "_driver_baseline_filter_chain", omit_woofer_crossover
    )

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("right"), validate=_valid_config))
    assert exc.value.reason == "crossover_graph_unprovable"


def test_precheck_emit_gate_refusal_surfaces_as_leader_error(
    monkeypatch, tmp_path
) -> None:
    """The emit gate refuses an unprotected tweeter with a ValueError. The reconciler's
    fail-safe to solo catches only RuntimeError, so the arm must convert it."""
    import jasper.active_speaker.graph.emit.pipeline as emit_pipeline

    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    # Without its high-pass the tweeter is unprotected, which provokes the gate.
    original = emit_pipeline._driver_baseline_filter_chain

    def _hp_stripped(preset, role, *args):
        names = original(preset, role, *args)
        return [n for n in names if not n.endswith("_hp")] if role == "tweeter" else names

    monkeypatch.setattr(emit_pipeline, "_driver_baseline_filter_chain", _hp_stripped)

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "driver_domain_emit_refused"
    assert isinstance(exc.value, RuntimeError)


def test_precheck_refuses_unprovable_bake_graph(monkeypatch, tmp_path) -> None:
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)

    def _selective(_topology, *, graph_text, **_kwargs):
        ok = yaml.safe_load(graph_text)["devices"]["playback"]["type"] != "File"
        return SimpleNamespace(
            allowed=ok,
            classification=(
                proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE
                if ok
                else "unsafe"
            ),
            issues=[] if ok else [{"code": "forced_bake"}],
        )

    monkeypatch.setattr(dynamic_bass, "classify_bass_extension_graph", _selective)

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "bake_graph_unprovable"


def test_precheck_fails_closed_on_unreadable_topology(monkeypatch, tmp_path) -> None:
    """An empty draft would let a flat full-range graph pass and reach the tweeter."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)

    def _boom(*a, **k):
        raise OutputTopologyError("topology.json corrupt")

    monkeypatch.setattr(output_topology_mod, "load_output_topology_strict", _boom)

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "topology_unreadable"


def test_precheck_bad_channel_fails_closed_as_leader_error(monkeypatch, tmp_path) -> None:
    """An active 2-way leader plays one inter-speaker channel."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)

    for bad in ("stereo", "sub"):
        with pytest.raises(alc.ActiveLeaderError) as exc:
            asyncio.run(alc.precheck_active_leader(_cfg(bad), validate=_valid_config))
        assert exc.value.reason == "channel_not_single_box_pick"


def test_precheck_fails_closed_when_snapcast_missing(monkeypatch, tmp_path) -> None:
    """The leader hosts the wire (snapserver) and plays its own channel (snapclient)."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setattr(
        shutil, "which",
        lambda name: None if name == "snapserver" else f"/usr/bin/{name}",
    )

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.precheck_active_leader(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "snapcast_unavailable"


def test_apply_bake_loads_camilla1_and_stashes(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "grouping_active_leader_bake.yml")
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    real_atomic_write = atomic_io.atomic_write_text

    def atomic_write_while_locked(path, text, *, mode):
        assert path == alc.LEADER_BAKE_PRIOR_STASH
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        real_atomic_write(path, text, mode=mode)

    monkeypatch.setattr(atomic_io, "atomic_write_text", atomic_write_while_locked)

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    applied = asyncio.run(alc.apply_active_leader_bake(camilla_factory=lambda: cam))

    assert applied == alc.LEADER_BAKE_CONFIG_PATH
    assert cam.loaded == [alc.LEADER_BAKE_CONFIG_PATH]
    assert role_stash.read_stash(alc.LEADER_BAKE_PRIOR_STASH) == (
        "/var/lib/camilladsp/configs/active_speaker_baseline.yml"
    )


def test_apply_bake_live_proof_failure_rolls_back_before_unlock(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(
        alc,
        "LEADER_BAKE_CONFIG_PATH",
        str(tmp_path / "grouping_active_leader_bake.yml"),
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    prior = str(tmp_path / "active_speaker_baseline.yml")

    async def refuse(
        cam,
        *,
        expected_config_path,
        expected_classification,
        **_kwargs,
    ):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        assert expected_config_path == alc.LEADER_BAKE_CONFIG_PATH
        assert (
            expected_classification
            == proof_verdict.GRAPH_PROGRAM_BAKE_PIPE
        )
        assert await cam.get_config_file_path() == alc.LEADER_BAKE_CONFIG_PATH
        raise RuntimeError("candidate proof refused")

    monkeypatch.setattr(fc, "prove_live_bass_extension_graph", refuse)
    cam = _FakeCamilla(current=prior)

    with pytest.raises(alc.ActiveLeaderError) as exc:
        asyncio.run(alc.apply_active_leader_bake(camilla_factory=lambda: cam))

    assert exc.value.reason == "bake_graph_unprovable"
    # Reconcile logs str(e) and never walks __cause__, so the reason token is not enough.
    assert "candidate proof refused" in str(exc.value)
    assert cam.loaded == [alc.LEADER_BAKE_CONFIG_PATH, prior]
    assert role_stash.read_stash(alc.LEADER_BAKE_PRIOR_STASH) is None
    assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is None


def test_apply_bake_does_not_stash_itself(monkeypatch, tmp_path) -> None:
    """From a stash of the bake itself, the unwind would never escape."""
    monkeypatch.setattr(
        alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "grouping_active_leader_bake.yml")
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())

    cam = _FakeCamilla(current=str(tmp_path / "grouping_active_leader_bake.yml"))
    asyncio.run(alc.apply_active_leader_bake(camilla_factory=lambda: cam))
    assert role_stash.read_stash(alc.LEADER_BAKE_PRIOR_STASH) is None


def test_seed_crossover_statefile_points_at_driver_domain(monkeypatch, tmp_path) -> None:
    """The install seed is flat."""
    from jasper.active_speaker.graph.proof.loaded_graph import parse_camilla_statefile_config_path

    monkeypatch.setattr(
        alc, "CROSSOVER_CONFIG_PATH", str(tmp_path / "grouping_active_leader_crossover.yml")
    )
    statefile = tmp_path / "crossover-statefile.yml"
    monkeypatch.setenv("JASPER_CAMILLA2_STATEFILE", str(statefile))

    written = alc.seed_crossover_statefile()

    assert written == str(statefile)
    text = statefile.read_text(encoding="utf-8")
    assert parse_camilla_statefile_config_path(text) == alc.CROSSOVER_CONFIG_PATH


def _patch_restore_reproof(monkeypatch, *, allowed: bool):
    monkeypatch.setattr(
        output_topology_mod, "load_output_topology_strict", lambda *a, **k: object()
    )

    def decide(_topology, *, current_config_path=None, **_kwargs):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        graph = SimpleNamespace(
            allowed=allowed,
            classification="x" if allowed else "unsafe",
            issues=[],
        )
        return SimpleNamespace(
            current_graph=graph,
            selected_config_path=(str(current_config_path) if allowed else None),
        )

    monkeypatch.setattr(
        apply_select, "safe_graph_for_current_topology", decide
    )


def test_restore_prefers_leader_stash(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "grouping_active_leader_bake.yml")
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    _patch_restore_reproof(monkeypatch, allowed=True)
    solo = tmp_path / "active_speaker_baseline.yml"
    solo.write_text("# solo active baseline\n", encoding="utf-8")
    role_stash.write_stash(str(solo), alc.LEADER_BAKE_PRIOR_STASH)
    real_clear_stash = role_stash.clear_stash

    def clear_stash_while_locked(path):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        real_clear_stash(path)

    monkeypatch.setattr(role_stash, "clear_stash", clear_stash_while_locked)

    cam = _FakeCamilla(current=alc.LEADER_BAKE_CONFIG_PATH)
    restored = asyncio.run(alc.restore_active_leader_solo(camilla_factory=lambda: cam))

    assert restored == str(solo)
    assert cam.loaded == [str(solo)]
    assert role_stash.read_stash(alc.LEADER_BAKE_PRIOR_STASH) is None


def test_restore_refuses_unprovable_candidate_never_loads_passive(
    monkeypatch, tmp_path,
) -> None:
    """Never a passive graph on the active sink: camilla#1 stays on its current safe graph."""
    monkeypatch.setattr(
        alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "grouping_active_leader_bake.yml")
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", str(tmp_path / "no_durable.yml"))
    _patch_restore_reproof(monkeypatch, allowed=False)
    corrupt = tmp_path / "active_speaker_baseline.yml"
    corrupt.write_text("# a flat/passive config that slipped onto disk\n", encoding="utf-8")
    role_stash.write_stash(str(corrupt), alc.LEADER_BAKE_PRIOR_STASH)

    cam = _FakeCamilla(current=alc.LEADER_BAKE_CONFIG_PATH)
    restored = asyncio.run(alc.restore_active_leader_solo(camilla_factory=lambda: cam))

    assert restored is None
    assert cam.loaded == []


def test_restore_noop_when_solo_box(monkeypatch, tmp_path) -> None:
    """A box that never led a bond has no leader stash."""
    monkeypatch.setattr(
        alc, "LEADER_BAKE_CONFIG_PATH", str(tmp_path / "grouping_active_leader_bake.yml")
    )
    monkeypatch.setattr(alc, "LEADER_BAKE_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    restored = asyncio.run(alc.restore_active_leader_solo(camilla_factory=lambda: cam))

    assert restored is None
    assert cam.loaded == []
