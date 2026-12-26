# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.output.topology import OutputTopologyError
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._log_events import event_field_maps
from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank
from tests.active_speaker_fixtures import mono_output_topology, standard_design_draft
from tests.multiroom_reconcile_fixtures import _FakeCamilla

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")
import yaml

from jasper.platform.log_event import log_event

import jasper.active_speaker.declaration.crossover_preview as crossover_preview_mod
import jasper.active_speaker.declaration.draft as design_draft_mod
from jasper.active_speaker.graph.proof import dynamic_bass
from jasper.active_speaker.tune.apply import select as apply_select
from jasper.active_speaker.graph.proof import verdict as proof_verdict
import jasper.camilla.apply as dsp_apply_mod
import jasper.output.topology_store as output_topology_mod
from jasper.multiroom import follower_config as fc
from jasper.multiroom import role_stash
from jasper.grouping.config import GroupingConfig

# The same evidence that the solo apply uses.
from tests.active_speaker.tune.test_active_speaker_baseline_profile import (
    _draft,
    _dac8x_topology,
    _valid_config,
)
from jasper.active_speaker.tune.base import candidate_from_design_draft
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.declaration.layout import build_speaker_layout
from jasper.audio_measurement.geometry import rig

from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset
from jasper.active_speaker.graph.emit.devices import active_emit_devices
from jasper.camilla.config_contract import DEFAULT_CHUNKSIZE
from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE
from jasper.route.grouping_ring import (
    GROUPING_RING_FORMAT,
    GROUPING_RING_PCM,
    GROUPING_RING_PERIOD_FRAMES,
)
from tests.active_speaker_fixtures import driver_domain_graph
from tests.active_speaker.declaration.test_active_speaker_profile import _two_way_preset

_REAL_PROVE_LIVE_BASS_EXTENSION_GRAPH = fc.prove_live_bass_extension_graph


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
            proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE,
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
        role="follower",
        channel=channel,
        bond_id="bond1",
        leader_addr="jts.local",
        buffer_ms=400,
        codec="flac",
        trim_db=trim_db,
        error=None,
    )


def _patch_evidence(monkeypatch, tmp_path, topology, draft, preview):
    from tests.active_speaker_fixtures import declared_graph_fixture

    monkeypatch.setattr("jasper.active_speaker.tune.compile.load_tuning_declaration",
                        lambda topology: declared_graph_fixture(topology, draft)[0])
    # The re-proof uses the strict, fail-closed loader.
    monkeypatch.setattr(
        output_topology_mod, "load_output_topology_strict", lambda *a, **k: topology
    )
    monkeypatch.setattr(design_draft_mod, "load_design_draft", lambda *a, **k: draft)
    monkeypatch.setattr(
        crossover_preview_mod, "build_crossover_preview", lambda *a, **k: preview
    )
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "grouping_follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_STATE_PATH", str(tmp_path / "follower_state.json"))
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))


def _fake_apply_dsp_config():
    async def _apply(*, load_config, candidate_path, **_kw):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        await load_config(str(candidate_path))
        return SimpleNamespace(to_dict=lambda: {"result": "applied"})

    return _apply


def test_program_channel_for_fail_closed() -> None:
    assert fc.program_channel_for("left") == "left"
    assert fc.program_channel_for("right") == "right"
    assert fc.program_channel_for("mono") == "mono"
    for bad in ("stereo", "sub", "", "bogus"):
        with pytest.raises(fc.ActiveFollowerError) as exc:
            fc.program_channel_for(bad)
        assert exc.value.reason == "channel_not_single_box_pick"


def test_apply_emits_reproves_applies_and_stashes(monkeypatch, tmp_path) -> None:
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    real_write_stash = role_stash.write_stash

    def write_stash_while_locked(value, path):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        real_write_stash(value, path)

    monkeypatch.setattr(role_stash, "write_stash", write_stash_while_locked)

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    asyncio.run(fc.precheck_active_follower(_cfg("left"), validate=_valid_config))
    applied = asyncio.run(
        fc.apply_prebuilt_follower_config(camilla_factory=lambda: cam)
    )

    assert applied == fc.FOLLOWER_CONFIG_PATH
    assert cam.loaded == [fc.FOLLOWER_CONFIG_PATH]
    yaml_text = Path(fc.FOLLOWER_CONFIG_PATH).read_text(encoding="utf-8")
    assert "emit_active_speaker_driver_domain_config" in yaml_text
    assert "# program_channel=left" in yaml_text
    # Both halves: the ring PCM is raw, with no `plug`, so a wrong format fails at open.
    capture = yaml.safe_load(yaml_text)["devices"]["capture"]
    assert capture["device"] == GROUPING_RING_PCM
    assert capture["format"] == GROUPING_RING_FORMAT
    assert "active_baseline_headroom" not in yaml_text  # no leader-baked program domain
    assert role_stash.read_stash(fc.FOLLOWER_PRIOR_STASH) == (
        "/var/lib/camilladsp/configs/active_speaker_baseline.yml"
    )


def test_apply_live_proof_failure_rolls_back_before_unlock(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(
        fc,
        "FOLLOWER_CONFIG_PATH",
        str(tmp_path / "grouping_follower.yml"),
    )
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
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
        assert expected_config_path == fc.FOLLOWER_CONFIG_PATH
        assert (
            expected_classification
            == proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE
        )
        assert await cam.get_config_file_path() == fc.FOLLOWER_CONFIG_PATH
        raise RuntimeError("candidate proof refused")

    monkeypatch.setattr(fc, "prove_live_bass_extension_graph", refuse)
    cam = _FakeCamilla(current=prior)

    with pytest.raises(fc.ActiveFollowerError) as exc:
        asyncio.run(fc.apply_prebuilt_follower_config(camilla_factory=lambda: cam))

    assert exc.value.reason == "graph_unprovable"
    assert cam.loaded == [fc.FOLLOWER_CONFIG_PATH, prior]
    assert role_stash.read_stash(fc.FOLLOWER_PRIOR_STASH) is None
    assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is None


def test_a_cardioid_with_nothing_applied_bonds_with_its_rear_muted(monkeypatch, tmp_path) -> None:
    """The declared tune computes a rear stage that no applied record proves (ADR-0509)."""
    topology = build_speaker_layout(mono_output_topology(),
                                    {"layout": "mono", "crossover": "active", "channels": 3, "cardioid": True})
    draft = standard_design_draft(topology)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, build_crossover_preview(draft))
    monkeypatch.setattr(rig, "DEFAULT_PATH", str(tmp_path / "geometry.json"))
    rig.DeclaredGeometry(cabinet_width_m=0.2, cabinet_height_m=0.35, cabinet_depth_m=0.22,
                                          toe_in_degrees=0.0).save(tmp_path / "geometry.json")
    assert candidate_from_design_draft(topology, draft).rear_calibration

    assert asyncio.run(fc.precheck_active_follower(_cfg("left"), validate=_valid_config)) == fc.FOLLOWER_CONFIG_PATH


def test_apply_threads_pair_trim_into_driver_domain(monkeypatch, tmp_path) -> None:
    """Active followers clear outputd's trim lane, so the graph must carry the grouping trim."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    asyncio.run(
        fc.precheck_active_follower(_cfg("right", trim_db=-2.5), validate=_valid_config)
    )
    asyncio.run(fc.apply_prebuilt_follower_config(camilla_factory=lambda: cam))

    graph = yaml.safe_load(Path(fc.FOLLOWER_CONFIG_PATH).read_text())
    assert graph["filters"]["pair_balance_trim"]["parameters"]["gain"] == -2.5


def test_apply_refuses_unprovable_graph_no_emit(monkeypatch, tmp_path) -> None:
    """A graph that the re-proof refuses never reaches CamillaDSP."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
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

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    with pytest.raises(fc.ActiveFollowerError) as exc:
        asyncio.run(fc.precheck_active_follower(_cfg("right"), validate=_valid_config))
    assert exc.value.reason == "graph_unprovable"
    assert cam.loaded == []


def test_apply_emit_gate_refusal_surfaces_as_follower_error(
    monkeypatch, tmp_path
) -> None:
    """The L0 emit gate refuses an unprotected tweeter with a ValueError. It must become a
    RuntimeError, the only type on which the reconciler falls back to solo."""
    import jasper.active_speaker.graph.emit.pipeline as emit_pipeline

    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    # Strip the tweeter high-pass, so that the emitted graph has an unprotected tweeter.
    original = emit_pipeline._driver_baseline_filter_chain

    def _hp_stripped(preset, role, *args):
        names = original(preset, role, *args)
        return [n for n in names if not n.endswith("_hp")] if role == "tweeter" else names

    monkeypatch.setattr(emit_pipeline, "_driver_baseline_filter_chain", _hp_stripped)

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    with pytest.raises(fc.ActiveFollowerError) as exc:
        asyncio.run(fc.precheck_active_follower(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "driver_domain_emit_refused"
    assert isinstance(exc.value, RuntimeError)  # the type the reconciler catches
    assert cam.loaded == []  # no unprotected-tweeter emit reached CamillaDSP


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


@pytest.mark.parametrize(
    ("actual_path", "actual_classification"),
    [
        ("/tmp/wrong.yml", proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE),
        (None, proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE),
        (
            "/tmp/expected.yml",
            proof_verdict.GRAPH_APPROVED_ACTIVE_RUNTIME,
        ),
    ],
    ids=["wrong-path", "missing-path", "wrong-classification"],
)
def test_live_proof_requires_exact_candidate_path_and_classification(
    monkeypatch,
    actual_path,
    actual_classification,
) -> None:
    monkeypatch.setattr(
        output_topology_mod,
        "load_output_topology_strict",
        lambda: object(),
    )

    async def classify(*_args, **_kwargs):
        return proof_verdict.GraphSafety(
            classification=actual_classification,
            allowed=True,
            config_path=actual_path,
        )

    monkeypatch.setattr(
        dynamic_bass,
        "classify_active_bass_extension_graph",
        classify,
    )

    with pytest.raises(RuntimeError, match="live bass-extension graph proof failed"):
        asyncio.run(
            _REAL_PROVE_LIVE_BASS_EXTENSION_GRAPH(
                _FakeCamilla(current="/tmp/expected.yml"),
                expected_config_path="/tmp/expected.yml",
                expected_classification=(
                    proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE
                ),
                settle_timeout_s=0.0,
            )
        )


def test_live_proof_waits_for_reload_to_replace_the_previous_graph(monkeypatch):
    monkeypatch.setattr(output_topology_mod, "load_output_topology_strict", lambda: object())
    expected = proof_verdict.GraphSafety(
        classification=proof_verdict.GRAPH_PROGRAM_BAKE_PIPE,
        allowed=True, config_path="/tmp/paired.yml",
    )
    proofs = iter([
        proof_verdict.GraphSafety(
            classification=proof_verdict.GRAPH_APPROVED_ACTIVE_RUNTIME,
            allowed=True, config_path="/tmp/solo.yml",
        ),
        proof_verdict.GraphSafety(
            classification=proof_verdict.GRAPH_UNSAFE, allowed=False,
            issues=({"code": "bass_extension_active_snapshot_unstable"},),
        ),
        expected,
    ])

    async def classify(*_args, **_kwargs):
        return next(proofs)

    monkeypatch.setattr(dynamic_bass, "classify_active_bass_extension_graph", classify)
    result = asyncio.run(_REAL_PROVE_LIVE_BASS_EXTENSION_GRAPH(
        _FakeCamilla(current="/tmp/paired.yml"),
        expected_config_path="/tmp/paired.yml",
        expected_classification=proof_verdict.GRAPH_PROGRAM_BAKE_PIPE,
    ))
    assert result == expected


def test_live_proof_failure_carries_the_boundary_message(monkeypatch) -> None:
    monkeypatch.setattr(
        output_topology_mod,
        "load_output_topology_strict",
        lambda: object(),
    )

    async def classify(*_args, **_kwargs):
        return proof_verdict.GraphSafety(
            classification=proof_verdict.GRAPH_UNSAFE,
            allowed=False,
            issues=(
                {
                    "severity": "blocker",
                    "code": "bass_extension_active_snapshot_unstable",
                    "message": "the running CamillaDSP graph does not match it",
                },
            ),
        )

    monkeypatch.setattr(
        dynamic_bass,
        "classify_active_bass_extension_graph",
        classify,
    )

    with pytest.raises(RuntimeError, match="does not match it"):
        asyncio.run(
            _REAL_PROVE_LIVE_BASS_EXTENSION_GRAPH(
                _FakeCamilla(current="/tmp/expected.yml"),
                expected_config_path="/tmp/expected.yml",
                expected_classification=(
                    proof_verdict.GRAPH_DRIVER_DOMAIN_BASELINE
                ),
            )
        )


def test_reconcile_logs_the_boundary_reason_not_just_the_code(
    monkeypatch,
    tmp_path,
    caplog,
) -> None:
    monkeypatch.setattr(
        fc,
        "FOLLOWER_CONFIG_PATH",
        str(tmp_path / "grouping_follower.yml"),
    )
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    monkeypatch.setattr(
        output_topology_mod,
        "load_output_topology_strict",
        lambda: object(),
    )
    # Each distinct cause reports this same code, so only the message names the cause.
    reason = "the running CamillaDSP graph does not match the statefile-selected config"

    async def classify(*_args, **_kwargs):
        return proof_verdict.GraphSafety(
            classification=proof_verdict.GRAPH_UNSAFE,
            allowed=False,
            issues=(
                {
                    "severity": "blocker",
                    "code": "bass_extension_active_snapshot_unstable",
                    "message": reason,
                },
            ),
        )

    monkeypatch.setattr(
        dynamic_bass,
        "classify_active_bass_extension_graph",
        classify,
    )
    # The real prover, over the autouse stub.
    monkeypatch.setattr(
        fc,
        "prove_live_bass_extension_graph",
        _REAL_PROVE_LIVE_BASS_EXTENSION_GRAPH,
    )

    with pytest.raises(fc.ActiveFollowerError) as caught:
        asyncio.run(
            fc.apply_prebuilt_follower_config(
                camilla_factory=lambda: _FakeCamilla(
                    current=str(tmp_path / "active_speaker_baseline.yml")
                )
            )
        )

    assert caught.value.reason == "graph_unprovable"

    # log_event renders `error=` as str(exception), so a detail that is not in the message does
    # not reach the journal.
    logger = logging.getLogger("jasper.multiroom.reconcile")
    with caplog.at_level(logging.ERROR, logger=logger.name):
        log_event(
            logger,
            "multiroom.reconcile.camilla_failed",
            action="active_follower_apply",
            error=caught.value,
            level=logging.ERROR,
        )
    line = caplog.records[-1].getMessage()

    assert "event=multiroom.reconcile.camilla_failed" in line
    assert reason in line, (
        "the operator-visible journal line does not name the cause; it reads: "
        f"{line}"
    )


def test_restore_prefers_stash(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "grouping_follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    _patch_restore_reproof(monkeypatch, allowed=True)
    solo = tmp_path / "active_speaker_baseline.yml"
    solo.write_text("# solo active baseline\n", encoding="utf-8")
    role_stash.write_stash(str(solo), fc.FOLLOWER_PRIOR_STASH)
    real_clear_stash = role_stash.clear_stash

    def clear_stash_while_locked(path):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        real_clear_stash(path)

    monkeypatch.setattr(role_stash, "clear_stash", clear_stash_while_locked)

    cam = _FakeCamilla(current=fc.FOLLOWER_CONFIG_PATH)
    restored = asyncio.run(fc.restore_active_follower_solo(camilla_factory=lambda: cam))

    assert restored == str(solo)
    assert cam.loaded == [str(solo)]
    assert role_stash.read_stash(fc.FOLLOWER_PRIOR_STASH) is None  # cleared on success


def test_restore_live_proof_failure_rolls_back_and_keeps_stash(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(
        fc,
        "FOLLOWER_CONFIG_PATH",
        str(tmp_path / "grouping_follower.yml"),
    )
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    _patch_restore_reproof(monkeypatch, allowed=True)
    solo = tmp_path / "active_speaker_baseline.yml"
    solo.write_text("# solo active baseline\n", encoding="utf-8")
    role_stash.write_stash(str(solo), fc.FOLLOWER_PRIOR_STASH)

    async def refuse(
        cam,
        *,
        expected_config_path,
        expected_classification,
        **_kwargs,
    ):
        assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is not None
        assert expected_config_path == str(solo)
        assert (
            expected_classification
            == proof_verdict.GRAPH_APPROVED_ACTIVE_RUNTIME
        )
        assert await cam.get_config_file_path() == str(solo)
        raise RuntimeError("restore proof refused")

    monkeypatch.setattr(fc, "prove_live_bass_extension_graph", refuse)
    cam = _FakeCamilla(current=fc.FOLLOWER_CONFIG_PATH)

    with pytest.raises(fc.ActiveFollowerError) as exc:
        asyncio.run(fc.restore_active_follower_solo(camilla_factory=lambda: cam))

    assert exc.value.reason == "restore_graph_unprovable"
    # reconcile logs str(e) and never walks __cause__, so the cause must be in the message.
    assert "restore proof refused" in str(exc.value)
    assert cam.loaded == [str(solo), fc.FOLLOWER_CONFIG_PATH]
    assert role_stash.read_stash(fc.FOLLOWER_PRIOR_STASH) == str(solo)
    assert dsp_apply_mod._DSP_LOCK_OWNERSHIP.get() is None


def test_restore_refuses_unprovable_candidate_never_loads_passive(
    monkeypatch, tmp_path,
) -> None:
    """A corrupt or flat stash must never be loaded onto the active sink."""
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "grouping_follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    # No durable baseline on disk, so the stash is the only candidate.
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", str(tmp_path / "no_durable_baseline.yml"))
    _patch_restore_reproof(monkeypatch, allowed=False)
    corrupt = tmp_path / "active_speaker_baseline.yml"
    corrupt.write_text("# a flat/passive config that slipped onto disk\n", encoding="utf-8")
    role_stash.write_stash(str(corrupt), fc.FOLLOWER_PRIOR_STASH)

    cam = _FakeCamilla(current=fc.FOLLOWER_CONFIG_PATH)
    restored = asyncio.run(fc.restore_active_follower_solo(camilla_factory=lambda: cam))

    assert restored is None
    assert cam.loaded == []


def test_restore_refuses_candidate_when_reproof_has_no_graph(
    monkeypatch, tmp_path, caplog,
) -> None:
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "grouping_follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())
    monkeypatch.setattr(
        output_topology_mod, "load_output_topology_strict", lambda *a, **k: object()
    )
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", str(tmp_path / "no_baseline.yml"))
    monkeypatch.setattr(
        apply_select,
        "safe_graph_for_current_topology",
        lambda *_a, **_k: SimpleNamespace(
            current_graph=None,
            selected_config_path=None,
            issues=({"code": "candidate_unavailable"},),
        ),
    )
    candidate = tmp_path / "active_speaker_baseline.yml"
    candidate.write_text("# candidate with unavailable proof\n", encoding="utf-8")
    role_stash.write_stash(str(candidate), fc.FOLLOWER_PRIOR_STASH)

    cam = _FakeCamilla(current=fc.FOLLOWER_CONFIG_PATH)
    restored = asyncio.run(fc.restore_active_follower_solo(camilla_factory=lambda: cam))

    assert restored is None
    assert cam.loaded == []
    (fields,) = event_field_maps(
        caplog, "multiroom.camilla_apply", result="active_follower_restore_skip_unsafe"
    )
    assert fields["classification"] == "unavailable"
    assert "candidate_unavailable" in fields["issues"]


def test_precheck_fails_closed_on_unreadable_topology(monkeypatch, tmp_path) -> None:
    """The re-proof must use the STRICT topology loader."""
    topology = _dac8x_topology()
    draft = _draft(topology)
    preview = build_crossover_preview(draft)
    _patch_evidence(monkeypatch, tmp_path, topology, draft, preview)

    def _boom(*a, **k):
        raise OutputTopologyError("topology.json corrupt")

    monkeypatch.setattr(output_topology_mod, "load_output_topology_strict", _boom)

    with pytest.raises(fc.ActiveFollowerError) as exc:
        asyncio.run(fc.precheck_active_follower(_cfg("left"), validate=_valid_config))
    assert exc.value.reason == "topology_unreadable"


def test_restore_fails_closed_on_unreadable_topology_never_loads(
    monkeypatch, tmp_path,
) -> None:
    """The fail-soft loader returns an empty draft, against which a flat stash would pass."""
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "grouping_follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())

    def _boom(*a, **k):
        raise OutputTopologyError("topology.json corrupt")

    monkeypatch.setattr(output_topology_mod, "load_output_topology_strict", _boom)
    flat = tmp_path / "active_speaker_baseline.yml"
    flat.write_text("# flat full-range config\n", encoding="utf-8")
    role_stash.write_stash(str(flat), fc.FOLLOWER_PRIOR_STASH)

    cam = _FakeCamilla(current=fc.FOLLOWER_CONFIG_PATH)
    restored = asyncio.run(fc.restore_active_follower_solo(camilla_factory=lambda: cam))

    assert restored is None
    assert cam.loaded == []


def test_restore_noop_when_solo_box(monkeypatch, tmp_path) -> None:
    """There is no stash and the box is not on the follower config."""
    monkeypatch.setattr(fc, "FOLLOWER_CONFIG_PATH", str(tmp_path / "grouping_follower.yml"))
    monkeypatch.setattr(fc, "FOLLOWER_PRIOR_STASH", str(tmp_path / "stash.txt"))
    monkeypatch.setattr(dsp_apply_mod, "apply_dsp_config", _fake_apply_dsp_config())

    cam = _FakeCamilla(current="/var/lib/camilladsp/configs/active_speaker_baseline.yml")
    restored = asyncio.run(fc.restore_active_follower_solo(camilla_factory=lambda: cam))

    assert restored is None
    assert cam.loaded == []


# snapclient is the only rate tracker, because the grouping ring reports a real `snd_pcm_delay`.
# A ring PCM is an ioplug (`snd_pcm_info.card` is -1), so CamillaDSP's `enable_rate_adjust` on
# it does nothing. One CamillaDSP chunk is one ring slot.
# A bonded active endpoint always plays into the active ring: only a lab or CI override of the
# playback device reaches the DAC branch.

_PLAYBACK_BRANCHES = ("hw:CARD=DAC8x,DEV=0", RING_ACTIVE_PLAYBACK_DEVICE)


def _follower_driver_domain_devices(playback_device: str) -> dict:
    devices = active_emit_devices(playback_device)
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset("mono"))
    text = driver_domain_graph(
        preset,
        playback_device=playback_device,
        program_channel="left",
        capture_device=GROUPING_RING_PCM,
        capture_format=GROUPING_RING_FORMAT,
        playback_format=devices.playback_format,
        chunksize=devices.chunksize,
        target_level=devices.target_level,
        queuelimit=devices.queuelimit,
        enable_rate_adjust=devices.enable_rate_adjust,
    )
    return yaml.safe_load(text)["devices"]


def test_follower_clock_seam_chunk_is_the_ring_slot() -> None:
    assert (
        _follower_driver_domain_devices(RING_ACTIVE_PLAYBACK_DEVICE)["chunksize"]
        == GROUPING_RING_PERIOD_FRAMES
    )
    # The DAC sink has no opinion, so the shared default stands.
    assert (
        _follower_driver_domain_devices("hw:CARD=DAC8x,DEV=0")["chunksize"]
        == DEFAULT_CHUNKSIZE
    )


@pytest.mark.parametrize("playback_device", _PLAYBACK_BRANCHES)
def test_follower_clock_seam_no_resampler(playback_device: str) -> None:
    # One rate on both branches. An async resampler with rate adjust oscillates (CamillaDSP #207).
    devices = _follower_driver_domain_devices(playback_device)
    assert "resampler" not in devices
    assert "resampler_type" not in devices


def test_follower_clock_seam_rate_adjust_follows_the_sink() -> None:
    assert (
        _follower_driver_domain_devices(RING_ACTIVE_PLAYBACK_DEVICE)[
            "enable_rate_adjust"
        ]
        is False
    )
    assert (
        _follower_driver_domain_devices("hw:CARD=DAC8x,DEV=0")["enable_rate_adjust"]
        is True
    )


@pytest.mark.parametrize("playback_device", _PLAYBACK_BRANCHES)
def test_follower_capture_is_the_raw_grouping_ring(playback_device: str) -> None:
    # A `plug` wrapper would convert in front of single-valued hw_params, and any format but the
    # conf.d one fails at open.
    assert "plug" not in GROUPING_RING_PCM
    assert GROUPING_RING_FORMAT == "S16_LE"
    devices = _follower_driver_domain_devices(playback_device)
    assert devices["capture"]["type"] == "Alsa"
    assert devices["capture"]["device"] == GROUPING_RING_PCM
    assert devices["capture"]["format"] == GROUPING_RING_FORMAT
