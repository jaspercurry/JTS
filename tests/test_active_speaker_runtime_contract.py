# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import ast
import asyncio
import collections
import copy
from dataclasses import replace
import json
import subprocess
import sys

import pytest
import yaml

from pathlib import Path

from jasper.active_speaker.tune.apply import select as graph_selector
from jasper.active_speaker.graph.proof import dynamic_bass as bass_extension
from jasper.active_speaker.graph.proof.active import LINEARIZATION_HEADROOM_UNPROVEN_CODE
from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.graph.emit.program_bake import (
    ACTIVE_PROGRAM_BAKE_SOURCE,
    emit_active_speaker_program_bake_config,
)
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError, ActiveSpeakerPreset
from jasper.active_speaker.graph.emit.filters import BASELINE_LIMITER_CLIP_LIMIT_DB
from jasper.active_speaker.graph.names import STARTUP_MUTE_GAIN_DB
from jasper.active_speaker.graph.names import driver_linearization_shelf_name, driver_linearization_taper_name
from jasper.active_speaker.graph.proof.loaded_graph import (
    CAMILLA_CLASS_ACTIVE_PARKED,
    read_camilla_statefile_config_path,
)
from jasper.active_speaker.declaration.commission_preset import resolve_commission_preset
from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidate
from jasper.active_speaker.tune.compile import MeasurementGraphProfile, compile_tuning_graph
from jasper.camilla.emit import MONO_SUM_GAIN_DB, mono_sum_sources
from jasper.active_speaker.graph.output_contract import (
    ACTIVE_PROGRAM_SOURCE,
    CONTRACT_ACTIVE_MONO_2WAY,
    CONTRACT_ACTIVE_MONO_3WAY,
    CONTRACT_ACTIVE_STEREO_2WAY,
    CONTRACT_ACTIVE_STEREO_3WAY,
    CONTRACT_NORMAL_MONO_FULL_RANGE,
    CONTRACT_NORMAL_STEREO_FULL_RANGE,
    CONTRACT_SUBWOOFER_PRESENT,
    classify_output_contract,
)
from jasper.route.outputd_lane import OUTPUTD_ENDPOINT_GRAPH_CLASSIFICATIONS
from jasper.active_speaker.graph.proof.flat import FLAT_PROGRAM_GRAPH_NOT_AUTHORIZED, FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER, FLAT_PROGRAM_GRAPH_UNCONFIGURED, flat_program_graph_block
from jasper.active_speaker.graph.proof.verdict import (
    GRAPH_APPROVED_ACTIVE_RUNTIME,
    GRAPH_DRIVER_DOMAIN_BASELINE,
    GRAPH_FLAT_FULL_RANGE,
    GRAPH_PARKED_ALL_MUTED,
    GRAPH_PROGRAM_BAKE_PIPE,
    GRAPH_UNSAFE,
)
from jasper.active_speaker.graph.proof.loaded_graph import active_graph_is_parked
from jasper.active_speaker.tune.apply.select import (
    PARKED_MUTED_STATUS,
    build_parked_muted_graph,
    apply_safe_graph_decision_to_statefile,
    safe_graph_for_current_topology,
)
from jasper.active_speaker.graph.proof.dynamic_bass import (
    _normalized_graph_fingerprint,
    classify_active_bass_extension_graph,
    classify_bass_extension_graph,
)
from jasper.active_speaker.graph.proof.classify import classify_camilla_graph
from jasper.platform.biquad import FilterSpec, PeqFilter
from jasper.sound.profile import SimpleEq, SoundProfile

from tests._camilla_readback_double import (
    camilla_canonicalize,
    camilla_default_filled,
)
from tests._log_events import event_fields, event_records
from tests.active_speaker_fixtures import (
    empty_protection, driver_domain_graph, mono_output_topology, passive_stereo_output_topology,
    _topology, _full_range_stereo, _full_range_mono,
    _active_topology, _subwoofer_topology,
)
from jasper.output.topology import OUTPUT_TOPOLOGY_KIND, OutputTopology
from jasper.output.topology_store import (
    read_topology_fingerprint_stamp,
    statefile_topology_stamp_path,
    topology_fingerprint_stamp,
    stamp_statefile_convergence,
    statefile_unproved_stamp_path,
)
from tests.test_active_speaker_profile import _three_way_preset, _two_way_preset

ACTIVE_PCM = "hw:CARD=DAC8x,DEV=0"


def test_runtime_contract_import_leaves_numpy_unloaded():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import jasper.active_speaker.graph.proof.classify; "
         "raise SystemExit('numpy' in sys.modules)"],
        cwd=Path(__file__).resolve().parents[1], timeout=30, check=False,
    )
    assert result.returncode == 0


def _write_authority(
    tmp_path: Path,
    *,
    applied_config: Path | None = None,
) -> dict[str, Path]:
    applied = tmp_path / "applied-baseline.json"
    if applied_config is not None:
        applied.write_text(
            json.dumps({"config": {"path": str(applied_config)}}),
            encoding="utf-8",
        )
    return {"applied_baseline_path": applied}


def _flat_yaml() -> str:
    return (
        "devices:\n"
        "  samplerate: 48000\n"
        "  volume_limit: 0.0\n"
        "  playback:\n"
        "    type: Alsa\n"
        "    channels: 2\n"
        "    device: jts_ring_playback\n"
        "filters:\n"
        "  flat:\n"
        "    type: Gain\n"
        "    parameters: { gain: 0.0, mute: false }\n"
    )


def _active_baseline_yaml(
    layout: str,
    way: int,
    *,
    room_peqs: tuple[PeqFilter, ...] = (),
    preference_filters: tuple[FilterSpec, ...] = (),
    output_trim_db: float = 0.0,
    bass_extension=None,
) -> str:
    raw = _two_way_preset(layout) if way == 2 else _three_way_preset(layout)
    return emit_active_speaker_baseline_config(
        ActiveSpeakerPreset.from_mapping(raw),
        playback_device=ACTIVE_PCM,
        room_peqs=room_peqs,
        preference_filters=preference_filters,
        output_trim_db=output_trim_db,
        bass_extension=bass_extension,
    )


def _unproved_split_yaml() -> str:
    return _from_source(_active_baseline_yaml("mono", 2), "jasper.unknown.emitter")


def _from_source(text: str, source: str | None) -> str:
    line = next(line for line in text.splitlines(True) if line.startswith("# Source:"))
    return text.replace(line, f"# Source: {source}\n" if source else "")


def _driver_domain_yaml(
    layout: str,
    way: int,
    *,
    channel: str = "left",
    pair_trim_db: float = 0.0,
    bass_extension=None,
) -> str:
    raw = _two_way_preset(layout) if way == 2 else _three_way_preset(layout)
    return driver_domain_graph(
        ActiveSpeakerPreset.from_mapping(raw),
        playback_device=ACTIVE_PCM,
        program_channel=channel,
        pair_trim_db=pair_trim_db,
        bass_extension=bass_extension,
    )


def _persisted_boundary(
    tmp_path: Path,
    *,
    topology: OutputTopology,
    graph_text: str,
    bass_extension: dict | None = None,
) -> dict[str, object]:
    config = tmp_path / "active-speaker-baseline.yml"
    config.write_text(graph_text, encoding="utf-8")
    applied = {"recomposition_snapshot": {"bass_extension": bass_extension or {}}}
    applied["status"] = "applied"
    applied["config"] = {"path": str(config)}
    applied_path = tmp_path / "applied-baseline.json"
    applied_path.write_text(json.dumps(applied), encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(
        f"config_path: {config}\nvolume: -18.0\nmute: false\n",
        encoding="utf-8",
    )
    return {
        "topology": topology,
        "config": config,
        "applied": applied,
        "applied_baseline_path": applied_path,
        "statefile_path": statefile,
    }


def _dynamic_bass_descriptor() -> dict:
    return {
        "linkwitz_transform": {"source_hz": 60.0, "source_q": 0.707, "target_hz": 48.0, "target_q": 0.707},
        "delta_highpass_hz": 20.0,
        "detector_lowpass_hz": 120.0,
        "compressor_threshold_dbfs": -12.0,
    }


@pytest.mark.parametrize("muted", [False, True])
async def test_compare_trim_cannot_become_durable_headroom_proof(tmp_path, monkeypatch, muted):
    from unittest.mock import Mock
    from jasper.active_speaker.rear.audition import MAX_COMPARE_TRIM_DB, rear_compare_yaml
    from tests.test_camilla_controller import _controller, _FakeClient
    from tests.test_rear_output_foundation import _cardioid_baseline

    _, topology, applied = _cardioid_baseline(linearization={"woofer": [
        {"biquad_type": "Peaking", "freq": 100.0, "q": 1.0, "gain": 3.0}]})
    compare = rear_compare_yaml(applied, rear_muted=muted, trim_db=MAX_COMPARE_TRIM_DB)
    applied_db, compare_db = (yaml.safe_load(text)["filters"]["active_baseline_headroom"]["parameters"]["gain"]
                              for text in (applied, compare))
    assert applied_db - compare_db == pytest.approx(MAX_COMPARE_TRIM_DB)
    cam = _controller(_FakeClient())
    for text in (applied, compare):
        assert cam._admit_graph(text, source="test", best_effort=False)
    authority = _persisted_boundary(tmp_path, topology=topology, graph_text=applied)
    paths = [authority[key] for key in ("config", "statefile_path", "applied_baseline_path")]
    before = [path.read_bytes() for path in paths]
    proof = Mock(side_effect=AssertionError("live compare reached durable proof"))
    monkeypatch.setattr(bass_extension, "_classify_bass_extension_snapshot", proof)
    async def active():
        return camilla_default_filled(compare)
    graph = await classify_active_bass_extension_graph(
        topology, statefile_path=authority["statefile_path"], read_active_graph_text=active,
        canonicalize_graph_text=camilla_canonicalize,
        applied_baseline_path=authority["applied_baseline_path"])
    assert not graph.allowed
    assert graph.issues[0]["code"] == "bass_extension_active_snapshot_unstable"
    proof.assert_not_called()
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize("tamper", [
    "descriptor", "compressor", "removed_descriptor", "processor_after_limiter",
])
def test_persisted_dynamic_graph_matches_saved_descriptor(
    tmp_path: Path,
    tamper: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    descriptor = _dynamic_bass_descriptor()
    text = _active_baseline_yaml("mono", 2, bass_extension=descriptor)
    authority = _persisted_boundary(
        tmp_path, topology=topology, graph_text=text, bass_extension=descriptor,
    )
    kwargs = {
        "evidence_source": "persisted_boot",
        "statefile_path": authority["statefile_path"],
        "applied_baseline_path": authority["applied_baseline_path"],
    }
    accepted = classify_bass_extension_graph(topology, **kwargs)
    assert accepted.allowed is True, accepted.issues
    assert accepted.details["bass_extension"]["compressor_threshold_dbfs"] == -12.0

    if tamper == "compressor":
        payload = yaml.safe_load(text)
        payload["processors"]["bass_ext_dynamic_compress_0"]["parameters"]["makeup_gain"] = 3.0
        authority["config"].write_text(_dump_baseline(text, payload), encoding="utf-8")
    elif tamper == "processor_after_limiter":
        payload = yaml.safe_load(text)
        payload["processors"]["unowned_gain"] = {
            "type": "Compressor",
            "parameters": {
                "channels": 2, "attack": 0.01, "release": 0.2,
                "threshold": 0.0, "factor": 1.0, "makeup_gain": 20.0,
                "monitor_channels": [0], "process_channels": [0],
            },
        }
        payload["pipeline"].append({"type": "Processor", "name": "unowned_gain"})
        authority["config"].write_text(_dump_baseline(text, payload), encoding="utf-8")
    else:
        applied = authority["applied"]
        if tamper == "descriptor":
            applied["recomposition_snapshot"]["bass_extension"]["compressor_threshold_dbfs"] = -13.0
        else:
            applied["recomposition_snapshot"].pop("bass_extension")
        authority["applied_baseline_path"].write_text(json.dumps(applied), encoding="utf-8")

    refused = classify_bass_extension_graph(topology, **kwargs)
    assert refused.allowed is False
    if tamper in {"descriptor", "compressor"}:
        assert refused.issues[0]["code"] == "bass_extension_block_invalid"


@pytest.mark.parametrize("tamper", ["rear_detector", "missing_rear_delta", "swapped_variants"])
def test_cardioid_dynamic_graph_uses_the_declared_front_detector(tamper):
    from tests.test_rear_output_foundation import _cardioid_baseline, _rear_document  # lazy: test fixture cycle

    descriptor = _dynamic_bass_descriptor()
    _, topology, text = _cardioid_baseline(bass_extension=descriptor)
    applied = {"recomposition_snapshot": {"bass_extension": descriptor, "rear_calibration": _rear_document()}}
    kwargs = {"evidence_source": "desired", "applied_baseline_state": applied}
    assert classify_bass_extension_graph(topology, graph_text=text, **kwargs).allowed
    payload = yaml.safe_load(text)
    parameters = payload["processors"]["bass_ext_dynamic_compress_0"]["parameters"]
    if tamper == "rear_detector":
        payload["mixers"]["bass_ext_dynamic_form_delta"]["mapping"][5]["sources"][0]["channel"] = 4
    elif tamper == "missing_rear_delta":
        parameters["process_channels"] = [3]
    else:
        raw = topology.to_dict()
        channels = raw["speaker_groups"][0]["channels"]
        channels[0]["output_variant"], channels[-1]["output_variant"] = "rear", "primary"
        topology = OutputTopology.from_mapping(raw)
    refused = classify_bass_extension_graph(topology, graph_text=_dump_baseline(text, payload), **kwargs)
    assert not refused.allowed
    assert refused.issues[0]["code"] == "bass_extension_block_invalid"


@pytest.mark.parametrize("definition,reference", [(True, False), (False, True), (True, True)])
def test_a_static_graph_carries_no_bass_filter_the_tune_did_not_declare(definition, reference) -> None:
    text = _active_baseline_yaml("mono", 2)
    payload = yaml.safe_load(text)
    if definition:
        payload["filters"]["bass_ext_lt"] = {"type": "Gain", "parameters": {"gain": 0.0}}
    if reference:
        payload["pipeline"].append({"type": "Filter", "channels": [0], "names": ["bass_ext_lt"]})
    graph = classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=_dump_baseline(text, payload))
    assert graph.allowed is False
    assert "bass_extension_block_forbidden" in {issue["code"] for issue in graph.issues}


def test_persisted_boot_boundary_accepts_saved_baseline_without_extension(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=_active_baseline_yaml("mono", 2),
    )

    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=authority["statefile_path"],
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert graph.allowed is True
    assert graph.details["bass_extension"] == {}


def test_desired_boundary_is_disk_free_and_rejects_persisted_paths(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    descriptor = _dynamic_bass_descriptor()
    applied = {"recomposition_snapshot": {"bass_extension": descriptor}}
    text = _active_baseline_yaml("mono", 2, bass_extension=descriptor)

    accepted = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=text,
        applied_baseline_state=applied,
    )
    refused = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=text,
        applied_baseline_state=applied,
        applied_baseline_path=tmp_path / "must-not-be-read.json",
    )

    assert accepted.allowed is True, accepted.issues
    assert refused.allowed is False
    assert refused.issues[0]["code"] == "bass_extension_source_invalid"


@pytest.mark.parametrize("graph_kind", ["solo", "driver_domain"])
@pytest.mark.parametrize(("clip_limit", "allowed"), [(-2.0, True), (1.0, False)])
@pytest.mark.parametrize("target_hz", [48.0, 19.0])
def test_desired_dynamic_graph_preserves_bass_owner_limiter_ceiling(
    graph_kind: str,
    clip_limit: float,
    allowed: bool,
    target_hz: float,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    descriptor = _dynamic_bass_descriptor()
    descriptor["linkwitz_transform"]["target_hz"] = target_hz
    applied = {"recomposition_snapshot": {"bass_extension": descriptor}}
    if graph_kind == "solo":
        text = _active_baseline_yaml(
            "mono", 2, bass_extension=descriptor
        )
    else:
        text = _driver_domain_yaml(
            "mono", 2, bass_extension=descriptor
        )

    pristine = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=text,
        applied_baseline_state=applied,
    )
    assert pristine.allowed is True, pristine.issues
    assert pristine.classification == (
        GRAPH_APPROVED_ACTIVE_RUNTIME
        if graph_kind == "solo"
        else GRAPH_DRIVER_DOMAIN_BASELINE
    )

    payload = yaml.safe_load(text)
    limiter = payload["filters"]["as_woofer_baseline_limiter"]["parameters"]
    assert limiter["clip_limit"] == BASELINE_LIMITER_CLIP_LIMIT_DB
    limiter["clip_limit"] = clip_limit

    graph = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=_dump_baseline(text, payload),
        applied_baseline_state=applied,
    )

    assert graph.allowed is allowed
    if not allowed:
        assert "active_output_driver_chain_unrecognized" in {
            issue["code"] for issue in graph.issues
        }


@pytest.mark.parametrize("applied_state", [None, [], "not-a-snapshot"])
def test_desired_boundary_requires_applied_snapshot(applied_state) -> None:
    topology = _active_topology("mono", "active_2_way")
    text = _active_baseline_yaml("mono", 2)

    accepted = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=text,
        applied_baseline_state={"recomposition_snapshot": {}},
    )
    refused = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=text,
        applied_baseline_state=applied_state,
    )

    assert accepted.allowed is True
    assert refused.allowed is False
    assert refused.issues[0]["code"] == "bass_extension_source_invalid"


@pytest.mark.parametrize("snapshot", ["invalid", [1]])
def test_desired_boundary_refuses_malformed_snapshot_without_raising(snapshot) -> None:
    graph = classify_bass_extension_graph(
        _active_topology("mono", "active_2_way"),
        evidence_source="desired",
        graph_text=_active_baseline_yaml("mono", 2),
        applied_baseline_state={"recomposition_snapshot": snapshot},
    )

    assert graph.allowed is False
    assert graph.issues[0]["code"] == "bass_extension_block_invalid"


def test_persisted_boundaries_reject_in_memory_applied_evidence(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=_active_baseline_yaml("mono", 2),
    )

    boot = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=authority["statefile_path"],
        applied_baseline_path=authority["applied_baseline_path"],
        applied_baseline_state=authority["applied"],
    )
    candidate = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_candidate",
        candidate_kind="explicit",
        candidate_path=authority["config"],
        applied_baseline_path=authority["applied_baseline_path"],
        applied_baseline_state=authority["applied"],
    )

    assert boot.allowed is False
    assert boot.issues[0]["code"] == "bass_extension_source_invalid"
    assert candidate.allowed is False
    assert candidate.issues[0]["code"] == "bass_extension_source_invalid"


@pytest.mark.parametrize("candidate_kind", ["explicit", "applied_baseline"])
def test_persisted_candidate_boundary_derives_only_declared_provenance(
    tmp_path: Path,
    candidate_kind: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=_active_baseline_yaml("mono", 2),
    )
    candidate_path = (
        authority["config"] if candidate_kind == "explicit" else None
    )

    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_candidate",
        candidate_kind=candidate_kind,
        candidate_path=candidate_path,
        applied_baseline_path=authority["applied_baseline_path"],
    )
    invalid = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_candidate",
        candidate_kind="applied_baseline",
        candidate_path=authority["config"],
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert graph.allowed is True
    assert invalid.allowed is False
    assert invalid.issues[0]["code"] == "bass_extension_candidate_invalid"


def test_persisted_boundary_retries_once_then_refuses_unstable_authority(
    tmp_path: Path,
    monkeypatch,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=_active_baseline_yaml("mono", 2),
    )
    changing_path = authority["applied_baseline_path"]
    calls = 0

    from jasper.active_speaker.graph.proof import dynamic_bass as contract_module

    real_read = contract_module._read_optional_bytes

    def alternating_read(path: Path):
        nonlocal calls
        if path == changing_path:
            calls += 1
            return b"first" if calls % 2 else b"second"
        return real_read(path)

    monkeypatch.setattr(contract_module, "_read_optional_bytes", alternating_read)
    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=authority["statefile_path"],
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert calls == 4
    assert graph.allowed is False
    assert graph.issues[0]["code"] == "bass_extension_snapshot_unstable"


@pytest.mark.parametrize(
    "mutation",
    ["selected_graph", "selector"],
    ids=["selected-graph", "selector-target"],
)
def test_persisted_boundary_refuses_selected_authority_mutation(
    tmp_path: Path,
    monkeypatch,
    mutation: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    text = _active_baseline_yaml("mono", 2)
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=text,
    )
    alternate = tmp_path / "alternate-active-speaker-baseline.yml"
    alternate.write_text(text, encoding="utf-8")
    selected_path = authority["config"]
    statefile_path = authority["statefile_path"]
    selected_bytes = selected_path.read_bytes()
    real_read = Path.read_bytes
    calls = 0

    def alternating_read(path: Path) -> bytes:
        nonlocal calls
        target = selected_path if mutation == "selected_graph" else statefile_path
        if path != target:
            return real_read(path)
        calls += 1
        if mutation == "selected_graph":
            suffix = b"# first\n" if calls % 2 else b"# second\n"
            return selected_bytes + suffix
        selected = selected_path if calls % 2 else alternate
        return f"config_path: {selected}\nvolume: -18.0\nmute: false\n".encode()

    monkeypatch.setattr(Path, "read_bytes", alternating_read)
    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=statefile_path,
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert calls == 4
    assert graph.allowed is False
    assert graph.issues[0]["code"] == "bass_extension_snapshot_unstable"


@pytest.mark.parametrize(
    ("candidate_kind", "mutation"),
    [
        ("explicit", "bytes"),
        ("applied_baseline", "bytes"),
        ("applied_baseline", "locator"),
    ],
)
def test_persisted_candidate_boundary_refuses_each_mutating_seam(
    tmp_path: Path,
    monkeypatch,
    candidate_kind: str,
    mutation: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    text = _active_baseline_yaml("mono", 2)
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=text,
    )
    selected_path = authority["config"]
    alternate = tmp_path / "alternate-candidate.yml"
    alternate.write_text(text, encoding="utf-8")
    calls = 0

    if mutation == "bytes":
        selected_bytes = selected_path.read_bytes()
        real_read = Path.read_bytes

        def alternating_read(path: Path) -> bytes:
            nonlocal calls
            if path != selected_path:
                return real_read(path)
            calls += 1
            suffix = b"# first\n" if calls % 2 else b"# second\n"
            return selected_bytes + suffix

        monkeypatch.setattr(Path, "read_bytes", alternating_read)
    else:
        from jasper.active_speaker.graph.proof import dynamic_bass as contract_module

        def alternating_locator(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            return selected_path if calls % 2 else alternate

        monkeypatch.setattr(
            contract_module,
            "_candidate_locator",
            alternating_locator,
        )

    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_candidate",
        candidate_kind=candidate_kind,
        candidate_path=selected_path if candidate_kind == "explicit" else None,
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert calls == 4
    assert graph.allowed is False
    assert graph.issues[0]["code"] == "bass_extension_snapshot_unstable"


@pytest.mark.parametrize("candidate_kind", ["explicit", "applied_baseline"])
def test_persisted_candidate_refuses_an_authority_mutation(
    tmp_path: Path,
    monkeypatch,
    candidate_kind: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    text = _active_baseline_yaml("mono", 2)
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=text,
    )
    selected_path = authority["config"]
    changing_path = authority["applied_baseline_path"]
    alternating_bytes = tuple(
        json.dumps({**authority["applied"], "snapshot_marker": marker}).encode("utf-8")
        for marker in ("first", "second")
    )
    calls = 0

    from jasper.active_speaker.graph.proof import dynamic_bass as contract_module

    real_read = contract_module._read_optional_bytes

    def alternating_read(path: Path):
        nonlocal calls
        if path != changing_path:
            return real_read(path)
        value = alternating_bytes[calls % 2]
        calls += 1
        return value

    monkeypatch.setattr(contract_module, "_read_optional_bytes", alternating_read)
    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_candidate",
        candidate_kind=candidate_kind,
        candidate_path=selected_path if candidate_kind == "explicit" else None,
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert calls == 4
    assert graph.allowed is False
    assert graph.issues[0]["code"] == "bass_extension_snapshot_unstable"


def test_persisted_boundary_refuses_embedded_nul_locator_without_raising(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    authority = _persisted_boundary(
        tmp_path,
        topology=topology,
        graph_text=_active_baseline_yaml("mono", 2),
    )
    authority["statefile_path"].write_text(
        "config_path: bad\x00path\nvolume: -18.0\nmute: false\n",
        encoding="utf-8",
    )

    graph = classify_bass_extension_graph(
        topology,
        evidence_source="persisted_boot",
        statefile_path=authority["statefile_path"],
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert graph.allowed is False
    assert graph.issues[0]["code"] == "bass_extension_snapshot_unstable"


_LIVE_UNSTABLE = "bass_extension_active_snapshot_unstable"


def _select(box: dict, path: object, *, volume: float = -18.0) -> None:
    box["statefile_path"].write_text(
        f"config_path: {path}\nvolume: {volume}\nmute: false\n", encoding="utf-8")


async def _classify_live(tmp_path: Path, live, *, graph_text=None, before=None, canonicalize=camilla_canonicalize):
    topology = _active_topology("mono", "active_2_way")
    text = graph_text or _active_baseline_yaml("mono", 2)
    box = _persisted_boundary(tmp_path, topology=topology, graph_text=text)
    box.update(text=text, alternate=tmp_path / "alternate-active-speaker-baseline.yml")
    box["alternate"].write_text(text, encoding="utf-8")
    if before:
        before(box)
    reads = 0

    async def read_live():
        nonlocal reads
        reads += 1
        return live(box, reads)

    graph = await classify_active_bass_extension_graph(
        topology,
        statefile_path=box["statefile_path"],
        read_active_graph_text=read_live,
        canonicalize_graph_text=canonicalize,
        applied_baseline_path=box["applied_baseline_path"],
    )
    return graph, reads, box


def _live_same(box, _read):
    return camilla_default_filled(box["text"])


def _live_while_the_volume_moves(box, _read):
    _select(box, box["config"], volume=-21.0)
    return camilla_default_filled(box["text"])


def _live_while_the_applied_record_moves(box, read):
    config = {"path": str(box["alternate"] if read % 2 else box["config"])}
    box["applied_baseline_path"].write_text(json.dumps({**box["applied"], "config": config}), encoding="utf-8")
    return camilla_default_filled(box["text"])


def _live_while_the_selector_moves(box, read):
    _select(box, box["alternate"] if read % 2 else box["config"])
    return camilla_default_filled(box["text"])


def _live_while_the_selected_file_moves(box, _read):
    before = box["config"].read_text(encoding="utf-8")
    after = box["text"] if before != box["text"] else box["text"] + "# snapshot churn\n"
    box["config"].write_text(after, encoding="utf-8")
    return before


def _live_at_another_rate(box, _read):
    payload = yaml.safe_load(box["text"])
    payload["devices"]["samplerate"] += 1
    return yaml.safe_dump(payload, sort_keys=False)


def _live_reader_fails(_box, _read):
    raise LookupError("untrusted live-reader failure")


@pytest.mark.parametrize(("live", "case", "reads", "mismatch"), [
    pytest.param(_live_while_the_applied_record_moves, {}, 2, False, id="applied_record_moves"),
    pytest.param(_live_at_another_rate, {}, 2, True, id="another_graph"),
    pytest.param(lambda _box, _read: None, {}, 2, False, id="none"),
    pytest.param(lambda _box, _read: b"not-text", {}, 2, False, id="non_text"),
    pytest.param(lambda _box, _read: "filters: [\n", {}, 2, True, id="malformed_yaml"),
    pytest.param(_live_while_the_selector_moves, {}, 2, False, id="selector_moves"),
    pytest.param(_live_while_the_selected_file_moves, {}, 2, False, id="selected_file_moves"),
    pytest.param(
        lambda _box, _read: "filters: [\n",
        {"before": lambda box: box["config"].write_text("filters: [\n", encoding="utf-8")},
        2, False, id="unparseable_selected_file"),
    pytest.param(
        lambda box, _read: box["text"], {"before": lambda box: _select(box, "bad\x00path")},
        0, False, id="embedded_nul_locator"),
    pytest.param(
        lambda box, _read: box["text"], {"graph_text": "graph: &graph [*graph]\n"}, 2, True, id="recursive_yaml"),
    pytest.param(_live_reader_fails, {}, 2, False, id="reader_error"),
])
async def test_live_boundary_refuses_what_it_cannot_hold_still(tmp_path: Path, live, case, reads, mismatch) -> None:
    graph, seen, _box = await _classify_live(tmp_path, live, **case)

    assert (graph.allowed, graph.issues[0]["code"], seen) == (False, _LIVE_UNSTABLE, reads)
    # Every refusal has the one code, so only the message tells a mismatch from a moving snapshot.
    assert ("does not match" in graph.issues[0]["message"]) is mismatch


async def test_live_boundary_keeps_readback_inside_whole_snapshot_sandwich(tmp_path: Path) -> None:
    graph, reads, _box = await _classify_live(tmp_path, _live_while_the_volume_moves)

    assert (graph.allowed, reads) == (True, 1)


async def test_live_boundary_preserves_stable_selected_classifier_issue(tmp_path: Path) -> None:
    active, _reads, box = await _classify_live(
        tmp_path, _live_same, graph_text=_from_source(_active_baseline_yaml("mono", 2), None))
    synchronous = classify_bass_extension_graph(
        _active_topology("mono", "active_2_way"),
        evidence_source="persisted_boot",
        statefile_path=box["statefile_path"],
        applied_baseline_path=box["applied_baseline_path"],
    )

    assert (synchronous.allowed, active.allowed) == (False, False)
    assert active.issues[0]["code"] == synchronous.issues[0]["code"] != _LIVE_UNSTABLE


@pytest.mark.parametrize("cancelled", ["reader", "canonicalizer"])
async def test_live_boundary_propagates_a_cancellation(tmp_path: Path, cancelled: str) -> None:
    def cancel(*_args):
        raise asyncio.CancelledError

    async def canonicalize(_text: str) -> str:
        cancel()

    with pytest.raises(asyncio.CancelledError):
        if cancelled == "reader":
            await _classify_live(tmp_path, cancel)
        else:
            await _classify_live(tmp_path, _live_same, canonicalize=canonicalize)


def test_no_topology_refuses_flat_outputd_cutover() -> None:
    topology = _topology([])
    graph = classify_camilla_graph(topology=topology, text=_flat_yaml())

    assert graph.classification == GRAPH_FLAT_FULL_RANGE
    assert graph.allowed is False
    assert graph.issues[0]["code"] == (
        "flat_full_range_graph_illegal_for_unconfigured_topology"
    )


def test_full_range_stereo_allows_flat_outputd_cutover() -> None:
    topology = _full_range_stereo()
    contract = classify_output_contract(topology)
    graph = classify_camilla_graph(topology=topology, text=_flat_yaml())

    assert contract.classification == CONTRACT_NORMAL_STEREO_FULL_RANGE
    assert contract.requires_roleful_graph is False
    assert graph.allowed is True


def test_full_range_mono_rejects_wider_flat_outputd_cutover(tmp_path: Path) -> None:
    topology = _full_range_mono()
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    decision = safe_graph_for_current_topology(
        topology,
        flat_config_path=flat,
        **_write_authority(tmp_path),
    )

    assert classify_output_contract(topology).classification == CONTRACT_NORMAL_MONO_FULL_RANGE
    assert decision.status == "blocked"
    assert "flat_full_range_graph_wider_than_topology" in {
        issue["code"] for issue in decision.issues
    }


# A mono layout claims one of the two flat outputs. The other must be hard muted, and the
# checker proves the mute from the YAML, not from the emitter's intent.


def _mono_flat_yaml(
    *,
    muted: int | None,
    terminal: bool = True,
    fold: int | None = None,
    fold_sources: list[tuple[int, float]] | None = None,
) -> str:
    chains = {0: ["flat"], 1: ["flat"]}
    filters = [
        "  flat:",
        "    type: Gain",
        "    parameters: { gain: 0.0, mute: false }",
    ]
    if muted is not None:
        name = f"as_out{muted}_commission_mute"
        chains[muted] = ["flat", name] if terminal else ["flat", name, "boost"]
        filters += [
            f"  {name}:",
            "    type: Gain",
            f"    parameters: {{ gain: {STARTUP_MUTE_GAIN_DB}, mute: true }}",
        ]
        if not terminal:
            filters += [
                "  boost:",
                "    type: Gain",
                "    parameters: { gain: 40.0, mute: false }",
            ]
    mixers: list[str] = []
    mixer_step: list[str] = []
    if fold is not None:
        if fold_sources is None:
            fold_sources = [
                (channel, gain_db) for channel, gain_db, _ in mono_sum_sources()
            ]
        summed = ", ".join(
            f"{{ channel: {channel}, gain: {gain_db}, inverted: false }}"
            for channel, gain_db in fold_sources
        )
        mixers = ["mixers:", "  master_gain:", "    channels: { in: 2, out: 2 }", "    mapping:"]
        for dest in range(2):
            route = summed if dest == fold else f"{{ channel: {dest}, gain: 0, inverted: false }}"
            mixers += [f"      - dest: {dest}", f"        sources: [{route}]"]
        mixer_step = ["  - type: Mixer", "    name: master_gain"]
    return "\n".join(
        [
            "devices:",
            "  samplerate: 48000",
            "  volume_limit: 0.0",
            "  playback:",
            "    type: Alsa",
            "    channels: 2",
            "    device: jts_ring_playback",
            "filters:",
            *filters,
            *mixers,
            "pipeline:",
            *mixer_step,
            "  - type: Filter",
            "    channels: [0]",
            f"    names: [{', '.join(chains[0])}]",
            "  - type: Filter",
            "    channels: [1]",
            f"    names: [{', '.join(chains[1])}]",
            "",
        ]
    )


def _full_range_mono_on(output_index: int) -> OutputTopology:
    return _topology(
        [
            {
                "id": "mono",
                "label": "Mono speaker",
                "kind": "mono",
                "mode": "full_range_passive",
                "channels": [
                    {"role": "full_range", "physical_output_index": output_index}
                ],
            }
        ],
        {"mono_group_id": "mono"},
    )


@pytest.mark.parametrize("assigned", [0, 1])
def test_full_range_mono_allows_flat_cutover_with_unclaimed_channel_muted(
    tmp_path: Path, assigned: int
) -> None:
    topology = _full_range_mono_on(assigned)
    unclaimed = 1 - assigned
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(
        _mono_flat_yaml(muted=unclaimed, fold=assigned), encoding="utf-8"
    )

    decision = safe_graph_for_current_topology(
        topology,
        flat_config_path=flat,
        **_write_authority(tmp_path),
    )

    assert decision.status == "select_flat"
    assert decision.fallback_graph is not None
    assert decision.fallback_graph.allowed is True
    assert decision.fallback_graph.details["hard_muted_outputs"] == [unclaimed]
    assert decision.fallback_graph.details["mono_fold_output"] == assigned


def test_rendered_mono_cutover_passes_the_statefile_guard_end_to_end(
    tmp_path: Path,
) -> None:
    from jasper.active_speaker.graph.emit.flat import emit_flat_outputd_cutover_config

    topology = _full_range_mono_on(0)
    flat = tmp_path / "outputd-cutover.yml"
    emit_flat_outputd_cutover_config(out_path=flat, topology=topology)

    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=tmp_path / "outputd-statefile.yml",
        flat_config_path=flat,
        **_write_authority(tmp_path),
    )

    assert decision.status == "select_flat"
    assert decision.fallback_graph.details["hard_muted_outputs"] == [1]
    assert decision.fallback_graph.details["mono_fold_output"] == 0
    # The ALSA device keeps the hardware width; only the graph is narrowed.
    assert "channels: 2" in flat.read_text()


def test_muting_the_CLAIMED_channel_does_not_buy_a_mono_topology_anything(
    tmp_path: Path,
) -> None:
    topology = _full_range_mono_on(0)
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_mono_flat_yaml(muted=0), encoding="utf-8")

    graph = classify_camilla_graph(topology=topology, text=flat.read_text())

    assert graph.allowed is False
    assert "flat_full_range_graph_wider_than_topology" in {
        issue["code"] for issue in graph.issues
    }


# A muted but unfolded mono graph plays only the left program channel. The checker proves
# the fold from the YAML, so it also refuses a hand-edited or stale config.


@pytest.mark.parametrize("assigned", [0, 1])
def test_mono_topology_refuses_a_muted_but_unfolded_graph(assigned: int) -> None:
    graph = classify_camilla_graph(
        topology=_full_range_mono_on(assigned),
        text=_mono_flat_yaml(muted=1 - assigned, fold=None),
    )

    assert graph.allowed is False
    assert graph.details["mono_fold_output"] == assigned
    # No layout code: the saved layout is correct, so the owner must not be told to save it again.
    assert [issue["code"] for issue in graph.issues] == [
        "flat_full_range_graph_mono_fold_missing"
    ]


@pytest.mark.parametrize("sources", [
    # Unity feeds sum 6 dB hotter than the clip-safe recipe.
    [(0, 0.0), (1, 0.0)],
    # -6.0 dB is a rounded MONO_SUM_GAIN_DB.
    [(0, -6.0), (1, -6.0)],
    # One program channel fed twice is still half the record.
    [(0, MONO_SUM_GAIN_DB), (0, MONO_SUM_GAIN_DB)],
    [(0, MONO_SUM_GAIN_DB)],
])
def test_a_fold_that_is_present_but_wrong_does_not_prove_the_fold(
    sources: list[tuple[int, float]],
) -> None:
    graph = classify_camilla_graph(
        topology=_full_range_mono_on(0),
        text=_mono_flat_yaml(muted=1, fold=0, fold_sources=sources),
    )

    assert graph.allowed is False, sources
    assert "flat_full_range_graph_mono_fold_missing" in {
        issue["code"] for issue in graph.issues
    }


def test_folding_onto_the_MUTED_channel_does_not_prove_the_fold() -> None:
    graph = classify_camilla_graph(
        topology=_full_range_mono_on(0), text=_mono_flat_yaml(muted=1, fold=1)
    )

    assert graph.allowed is False
    assert "flat_full_range_graph_mono_fold_missing" in {
        issue["code"] for issue in graph.issues
    }


def test_a_defined_fold_the_pipeline_never_runs_does_not_prove_the_fold() -> None:
    """CamillaDSP skips a bypassed step, and a mixer that no pipeline step names never runs."""
    folded = _mono_flat_yaml(muted=1, fold=0)
    unwired = folded.replace("  - type: Mixer\n    name: master_gain\n", "")
    bypassed = folded.replace(
        "    name: master_gain\n", "    name: master_gain\n    bypassed: true\n"
    )
    assert unwired != folded and bypassed != folded

    for text in (unwired, bypassed):
        graph = classify_camilla_graph(topology=_full_range_mono_on(0), text=text)
        assert graph.allowed is False, text
        assert "flat_full_range_graph_mono_fold_missing" in {
            issue["code"] for issue in graph.issues
        }, text


def test_stereo_flat_graph_verdict_is_untouched_by_the_fold_proof() -> None:
    graph = classify_camilla_graph(topology=_full_range_stereo(), text=_flat_yaml())

    assert graph.allowed is True
    assert graph.classification == GRAPH_FLAT_FULL_RANGE
    assert graph.issues == ()
    assert graph.details["mono_fold_output"] is None


def test_bonded_leader_pipe_config_on_a_mono_box_stays_exempt() -> None:
    from jasper.grouping.snapfifo import SNAPFIFO
    from jasper.active_speaker.graph.emit.flat import emit_sound_config

    text = emit_sound_config(
        SoundProfile(enabled=False),
        playback_pipe_path=SNAPFIFO,
        enable_rate_adjust=False,
    )
    graph = classify_camilla_graph(topology=_full_range_mono_on(0), text=text)

    assert graph.allowed is True, graph.issues
    assert graph.classification == GRAPH_PROGRAM_BAKE_PIPE


def test_mute_that_is_not_terminal_does_not_count_as_muted() -> None:
    """A Gain after the mute in the same step re-amplifies it."""
    graph = classify_camilla_graph(
        topology=_full_range_mono_on(0),
        text=_mono_flat_yaml(muted=1, terminal=False),
    )

    assert graph.details["hard_muted_outputs"] == []
    assert graph.allowed is False


# YAML parses `True` and `true` to booleans. Only the quoted forms reach the string branch
# of `truthy_bool`.
@pytest.mark.parametrize("flag", [True, "true", "'true'", "'True'"])
def test_bypassed_step_does_not_count_as_muted(flag: object) -> None:
    """``bypassed: true`` forges the mute proof unless it is read."""
    muted = _mono_flat_yaml(muted=1)
    # The guard is wholesale: a bypass on an unrelated step also voids the proof.
    forged = muted.replace(
        "    channels: [1]\n", f"    bypassed: {flag}\n    channels: [1]\n"
    )
    unrelated = muted.replace(
        "    channels: [0]\n", f"    bypassed: {flag}\n    channels: [0]\n"
    )

    expected_type = str if isinstance(flag, str) and flag.startswith("'") else bool
    assert type(yaml.safe_load(forged)["pipeline"][1]["bypassed"]) is expected_type

    for text in (forged, unrelated):
        graph = classify_camilla_graph(topology=_full_range_mono_on(0), text=text)
        assert graph.details["hard_muted_outputs"] == [], text
        assert graph.allowed is False, text
        assert "flat_full_range_graph_wider_than_topology" in {
            issue["code"] for issue in graph.issues
        }


def test_step_after_the_mute_does_not_count_as_muted() -> None:
    muted = _mono_flat_yaml(muted=1)
    for suffix in (
        "  - type: Mixer\n    name: reinject\n",
        "  - type: Filter\n    names: [flat]\n",
        "  - type: Filter\n    channels: [1]\n    names: [flat]\n",
    ):
        graph = classify_camilla_graph(
            topology=_full_range_mono_on(0), text=muted + suffix
        )
        assert graph.details["hard_muted_outputs"] == [], suffix
        assert graph.allowed is False, suffix


def test_a_hard_mute_never_makes_a_flat_graph_legal_for_a_roleful_topology() -> None:
    """This refusal is about a protected driver, not about width, so a mute cannot lift it."""
    topology = _active_topology("mono", "active_2_way")

    for text in (_flat_yaml(), _mono_flat_yaml(muted=1)):
        graph = classify_camilla_graph(topology=topology, text=text)
        assert graph.allowed is False
        assert "flat_full_range_graph_illegal_for_roleful_topology" in {
            issue["code"] for issue in graph.issues
        }


@pytest.mark.parametrize(("topology", "width"), [
    pytest.param(_full_range_mono_on(4), 2, id="claim-past-the-graph"),
    pytest.param(_full_range_stereo(), 4, id="graph-past-the-program"),
])
def test_a_flat_graph_that_does_not_fit_the_layout_is_refused(topology, width) -> None:
    document = yaml.safe_load(_flat_yaml())
    document["devices"]["playback"]["channels"] = width
    # Hard mutes past the program leave the width as the only refusal.
    extra = list(range(2, width))
    document["pipeline"] = []
    for index in extra:
        mute = f"as_out{index}_commission_mute"
        document["filters"][mute] = {
            "type": "Gain", "parameters": {"gain": STARTUP_MUTE_GAIN_DB, "mute": True},
        }
        document["pipeline"].append({"type": "Filter", "channels": [index], "names": [mute]})
    graph = classify_camilla_graph(topology=topology, text=yaml.safe_dump(document))

    assert graph.details["hard_muted_outputs"] == extra
    assert graph.allowed is False
    assert graph.details["mono_fold_output"] is None
    assert "flat_full_range_graph_wider_than_topology" in {
        issue["code"] for issue in graph.issues
    }


@pytest.mark.parametrize(("layout", "way", "classification", "tweeters"), [
    ("mono", 2, CONTRACT_ACTIVE_MONO_2WAY, [1]),
    ("mono", 3, CONTRACT_ACTIVE_MONO_3WAY, [2]),
    ("stereo", 2, CONTRACT_ACTIVE_STEREO_2WAY, [1, 3]),
    ("stereo", 3, CONTRACT_ACTIVE_STEREO_3WAY, [2, 5]),
])
def test_active_layout_rejects_flat_and_allows_its_baseline(layout, way, classification, tweeters) -> None:
    topology = _active_topology(layout, f"active_{way}_way")
    flat = classify_camilla_graph(topology=topology, text=_flat_yaml())
    baseline = classify_camilla_graph(topology=topology, text=_active_baseline_yaml(layout, way))

    assert classify_output_contract(topology).classification == classification
    assert flat.allowed is False
    assert _baseline_codes(flat) == {"flat_full_range_graph_illegal_for_roleful_topology"}
    assert baseline.allowed is True
    assert baseline.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    assert baseline.details["tweeter_outputs"] == tweeters


def _baseline_codes(graph) -> set[str]:
    return {issue["code"] for issue in graph.issues}


def _classify_baseline(text: str):
    return classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"),
        text=text,
    )


def _dump_baseline(base: str, payload: dict) -> str:
    source = next(line for line in base.splitlines() if line.startswith("# Source:"))
    return f"{source}\n{yaml.safe_dump(payload, sort_keys=False)}"


@pytest.mark.parametrize("layout", ["mono", "stereo"])
@pytest.mark.parametrize("scope", ["candidate", "timing"])
@pytest.mark.parametrize("path,value,code", [
    ((), None, None),
    (("devices", "volume_limit"), None, "volume_limit_missing"),
    (("devices", "volume_limit"), 1.0, "volume_limit_positive"),
    (("pipeline",), None, "active_graph_output_routing_unproven"),
    (("pipeline", 2, "channels", -1), None, "active_output_driver_chain_unrecognized"),
    (("mixers", "split_active_1way", "mapping"), [], "active_graph_output_routing_unproven"),
    (("mixers", "split_active_1way", "mapping", 0, "sources", 0, "gain"), 1.0, "active_graph_output_routing_unproven"),
    (("mixers", "split_active_1way", "mapping", 0, "sources", 0, "mute"), True, "active_graph_output_routing_unproven"),
    (("pipeline", 1, "bypassed"), True, "active_graph_output_routing_unproven"),
    (("pipeline", 2, "bypassed"), True, "active_graph_output_routing_unproven"),
    (("filters", "as_full_range_baseline_gain", "parameters", "gain"), 1.0, "active_output_gain_positive"),
    (("filters", "as_full_range_baseline_limiter", "parameters", "clip_limit"), 1.0, "active_output_driver_chain_unrecognized"),
    (("filters", "active_baseline_headroom", "parameters", "gain"), 1.0, "active_baseline_headroom_invalid"),
    (("filters", "active_baseline_headroom", "parameters", "gain"), float("nan"), "active_baseline_headroom_invalid"),
    (("filters", "as_out0_commission_mute"), {"type": "Gain", "parameters": {"gain": -1, "mute": True}}, "active_graph_commission_mute_present"),
    (("mixers", "split_active_1way", "channels", "out"), 0, "active_graph_output_count_mismatch"),
    (("mixers", "split_active_1way", "channels", "out"), 3, "active_baseline_routes_unknown_outputs"),
])
def test_passive_tuning_graph_keeps_the_active_proof(layout, scope, path, value, code):
    topology = (mono_output_topology(mode="full_range_passive") if layout == "mono"
                else passive_stereo_output_topology())
    preset = resolve_commission_preset(topology, None)
    profile = MeasurementGraphProfile(preset, topology, {"full_range": 0}, ACTIVE_PCM, empty_protection(preset))
    candidate = MeasuredCrossoverCandidate(
        program_id="way1", analysis={"source": "prescribed"}, source_preset=preset,
        role_attenuations_db={"full_range": 0.0},
    )
    text = compile_tuning_graph(profile, candidate=candidate, scope=scope)
    if path:
        payload = yaml.safe_load(text)
        payload = _without(payload, path) if value is None else _replacing(payload, path, value)
        text = _dump_baseline(text, payload)
    graph = classify_bass_extension_graph(
        topology, evidence_source="desired", graph_text=text, applied_baseline_state={},
    )
    assert graph.allowed is (code is None)
    if code:
        assert code in _baseline_codes(graph)
    else:
        assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
        assert graph.issues == ()
        assert graph.details["required_outputs"] == ([0] if layout == "mono" else [0, 1])


def _cd_lowshelf() -> dict:
    return {"biquad_type": "Lowshelf", "freq": 8400.0, "q": 0.7071067811865476, "gain": -11.0}


def _cd_highshelf() -> dict:
    return {"biquad_type": "Highshelf", "freq": 6000.0, "q": 0.7071067811865476, "gain": -3.0}


def _cd_taper() -> dict:
    return {"biquad_type": "Highshelf", "freq": 20500.0, "q": 0.7071067811865476, "gain": -5.0}


def _cd_peak(freq: float, gain: float) -> dict:
    return {"biquad_type": "Peaking", "freq": freq, "q": 3.0, "gain": gain}


def _cd_linearized_baseline(linearization: dict) -> str:
    return emit_active_speaker_baseline_config(
        ActiveSpeakerPreset.from_mapping(_two_way_preset("mono")),
        playback_device=ACTIVE_PCM,
        linearization=linearization,
    )


def test_cd_horn_lowshelf_led_graph_reproves_safe() -> None:
    text = _cd_linearized_baseline({"tweeter": [_cd_lowshelf(), _cd_peak(6000.0, -5.0)]})
    graph = _classify_baseline(text)
    assert graph.allowed is True
    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME


def test_cd_horn_lowshelf_led_with_taper_graph_reproves_safe() -> None:
    text = _cd_linearized_baseline(
        {"tweeter": [_cd_lowshelf(), _cd_peak(6000.0, -5.0), _cd_taper()]}
    )
    graph = _classify_baseline(text)
    assert graph.allowed is True
    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME


def test_cd_horn_highshelf_still_accepted_at_shelf_slot() -> None:
    text = _cd_linearized_baseline({"tweeter": [_cd_highshelf(), _cd_peak(3400.0, -1.5)]})
    graph = _classify_baseline(text)
    assert graph.allowed is True
    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME


@pytest.mark.parametrize("bad_type", ["Peaking", "Notch"])
def test_cd_horn_wrong_subtype_at_shelf_slot_fails_closed(bad_type: str) -> None:
    text = _cd_linearized_baseline({"tweeter": [_cd_lowshelf(), _cd_peak(6000.0, -5.0)]})
    payload = yaml.safe_load(text)
    name = driver_linearization_shelf_name("tweeter")
    payload["filters"][name]["parameters"]["type"] = bad_type
    graph = _classify_baseline(_dump_baseline(text, payload))
    assert graph.allowed is False


def test_cd_horn_positive_gain_at_shelf_slot_fails_closed() -> None:
    text = _cd_linearized_baseline({"tweeter": [_cd_lowshelf(), _cd_peak(6000.0, -5.0)]})
    payload = yaml.safe_load(text)
    name = driver_linearization_shelf_name("tweeter")
    payload["filters"][name]["parameters"]["gain"] = 2.0
    graph = _classify_baseline(_dump_baseline(text, payload))
    assert graph.allowed is False


def test_cd_horn_wrong_subtype_at_taper_slot_fails_closed() -> None:
    text = _cd_linearized_baseline(
        {"tweeter": [_cd_lowshelf(), _cd_peak(6000.0, -5.0), _cd_taper()]}
    )
    payload = yaml.safe_load(text)
    name = driver_linearization_taper_name("tweeter")
    payload["filters"][name]["parameters"]["type"] = "Lowshelf"  # taper slot is Highshelf-only
    graph = _classify_baseline(_dump_baseline(text, payload))
    assert graph.allowed is False


def test_cd_horn_positive_gain_at_taper_slot_fails_closed() -> None:
    text = _cd_linearized_baseline(
        {"tweeter": [_cd_lowshelf(), _cd_peak(6000.0, -5.0), _cd_taper()]}
    )
    payload = yaml.safe_load(text)
    name = driver_linearization_taper_name("tweeter")
    payload["filters"][name]["parameters"]["gain"] = 1.0
    graph = _classify_baseline(_dump_baseline(text, payload))
    assert graph.allowed is False


# A wider headroom grid can make an emitted graph fail its own headroom proof (#2758). The
# refusal must name the arithmetic, not the chain order, and must not park the box silently.


def _under_charged_boosted_baseline() -> str:
    text = _cd_linearized_baseline({"tweeter": [_cd_peak(6245.0, 3.0)]})
    payload = yaml.safe_load(text)
    params = payload["filters"]["active_baseline_headroom"]["parameters"]
    params["gain"] = float(params["gain"]) + 3.0
    return _dump_baseline(text, payload)


def test_the_headroom_refusal_names_the_numbers_not_the_chain_order(caplog) -> None:
    graph = _classify_baseline(_under_charged_boosted_baseline())

    assert graph.allowed is False
    assert [issue["code"] for issue in graph.issues] == [LINEARIZATION_HEADROOM_UNPROVEN_CODE]
    fields = event_fields(caplog, "active_speaker.linearization_headroom_unproven")
    assert fields["output"] == "1"
    assert float(fields["peak_db"]) == pytest.approx(2.0, abs=1e-3)
    assert float(fields["peak_hz"]) == pytest.approx(6245.0, abs=0.1)


def test_a_graph_that_stops_proving_its_headroom_blocks_instead_of_silencing(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    current = tmp_path / "active_speaker_baseline.yml"
    current.write_text(_under_charged_boosted_baseline(), encoding="utf-8")

    decision = safe_graph_for_current_topology(
        topology,
        current_config_path=current,
        **_write_authority(
            tmp_path,
            # A commissioned box: the applied baseline is the file that the statefile loads, so
            # each blocker prints twice unless the selector removes the duplicate.
            applied_config=current,
        ),
    )

    assert decision.status == "blocked"
    assert decision.ok is False, "a green deploy onto a silent speaker"
    assert decision.selected_config_path is None
    assert "baseline-reemit" in decision.reason
    assert decision.preferred_graph is not None
    assert [i["code"] for i in decision.issues] == [
        LINEARIZATION_HEADROOM_UNPROVEN_CODE
    ]


def _with_commission_mute(text: str, *, muted: bool, wired: bool) -> str:
    payload = yaml.safe_load(text)
    payload["filters"]["as_out1_commission_mute"] = {
        "type": "Gain",
        "parameters": {
            "gain": STARTUP_MUTE_GAIN_DB if muted else 0.0, "inverted": False, "mute": muted,
        },
    }
    if wired:
        payload["pipeline"].append(
            {"type": "Filter", "channels": [1], "names": ["as_out1_commission_mute"]}
        )
    return _dump_baseline(text, payload)


@pytest.mark.parametrize("carrier", ["baseline", "driver_domain"])
@pytest.mark.parametrize(("change", "code"), [
    (lambda text: text, None),
    (lambda text: _from_source(text, None), "active_graph_source_unproven"),
    (lambda text: _from_source(text, "jasper.unknown.emitter"), "active_graph_source_unproven"),
    (lambda text: _from_source(text, ACTIVE_PROGRAM_SOURCE), "active_graph_program_shape_unproven"),
    (lambda text: _with_commission_mute(text, muted=True, wired=True), "active_graph_commission_mute_present"),
    (lambda text: _with_commission_mute(text, muted=False, wired=True), "active_graph_commission_mute_present"),
    (lambda text: _with_commission_mute(text, muted=True, wired=False), "active_graph_commission_mute_present"),
], ids=[
    "proved", "no_source", "unknown_source", "program_source",
    "muted", "audible", "defined_only",
])
def test_a_split_graph_outside_the_two_proved_shapes_is_refused(carrier, change, code) -> None:
    """Default refusal: a split graph needs a proof, not the absence of a fault."""
    text = {"baseline": _active_baseline_yaml, "driver_domain": _driver_domain_yaml}[carrier]("mono", 2)
    graph = _classify_baseline(change(text))

    assert graph.allowed is (code is None)
    if code:
        assert graph.classification == GRAPH_UNSAFE
        assert code in _baseline_codes(graph)


def test_the_flat_graphs_file_name_does_not_prove_a_split_graph() -> None:
    graph = classify_camilla_graph("/etc/camilladsp/outputd-cutover.yml", _full_range_stereo(), text=_unproved_split_yaml())

    assert (graph.classification, graph.allowed) == (GRAPH_UNSAFE, False)
    assert _baseline_codes(graph) == {"active_graph_source_unproven"}

    proved = classify_camilla_graph(
        "/etc/camilladsp/outputd-cutover.yml",
        _active_topology("mono", "active_2_way"),
        text=_active_baseline_yaml("mono", 2),
    )
    assert (proved.classification, proved.allowed) == (GRAPH_APPROVED_ACTIVE_RUNTIME, True)


def _put(*path, to):
    def edit(payload: dict) -> None:
        node = payload
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = to
    return edit


def _tail(channels: list, *names: str, **filters: dict):
    def edit(payload: dict) -> None:
        payload["filters"].update(copy.deepcopy(filters))
        payload["pipeline"].append({"type": "Filter", "channels": channels, "names": [*names, *filters]})
    return edit


def _before(name: str, step: int, forged: object, definition: dict | None = None):
    def edit(payload: dict) -> None:
        if definition:
            payload["filters"][forged] = definition
        names = payload["pipeline"][step]["names"]
        names.insert(names.index(name), forged)
    return edit


def _limiter_before_the_split(payload: dict) -> None:
    payload["pipeline"][2]["names"].remove("as_woofer_baseline_limiter")
    payload["pipeline"].insert(1, {"type": "Filter", "channels": [0], "names": ["as_woofer_baseline_limiter"]})
    _tail([0], forged=_peak(2000.0))(payload)


def _delay_and_tail(payload: dict) -> None:
    payload["filters"]["as_woofer_delay"]["parameters"]["delay"] = 10.0
    _tail([0], forged=_delay(15.0))(payload)


def _ungrouped_role(payload: dict) -> None:
    woofer_step = payload["pipeline"][2]
    assert woofer_step["channels"] == [0, 2]
    woofer_step["channels"] = [0]
    payload["pipeline"].insert(3, {**woofer_step, "channels": [2]})


def _gain(gain: object, *, mute: bool = False) -> dict:
    return {"type": "Gain", "parameters": {"gain": gain, "inverted": False, "mute": mute}}


def _delay(ms: float) -> dict:
    return {"type": "Delay", "parameters": {"delay": ms, "unit": "ms"}}


def _peak(freq: float) -> dict:
    return {"type": "Biquad", "parameters": {"type": "Peaking", "freq": freq, "q": 1.0, "gain": 60.0}}


_CHAIN = "active_output_driver_chain_unrecognized"
_TAIL = "active_output_post_limiter_filter_unsafe"
_ORDER = "active_output_limiter_order_invalid"
_CEILING = "active_output_delay_ceiling_exceeded"
_SPLIT_AGAIN = {"type": "Mixer", "name": "split_active_2way"}


@pytest.mark.parametrize(("edit", "code"), [
    pytest.param(edit, code, id=name) for name, edit, code in [
        ("headroom_unwired", _put("pipeline", 0, "names", to=[]), "active_baseline_headroom_unwired"),
        ("positive_headroom_gain", _put("filters", "active_baseline_headroom", "parameters", "gain", to=2.0),
         "active_baseline_headroom_invalid"),
        ("missing_driver_chain",
         _put("pipeline", 2, "names", to=["as_woofer_woofer_tweeter_lp", "as_woofer_delay"]), _CHAIN),
        ("positive_driver_gain", _put("filters", "as_woofer_baseline_gain", "parameters", "gain", to=3.0), _CHAIN),
        ("positive_limiter_clip",
         _put("filters", "as_woofer_baseline_limiter", "parameters", "clip_limit", to=1.0), _CHAIN),
        ("positive_tweeter_limiter_clip",
         _put("filters", "as_tweeter_baseline_limiter", "parameters", "clip_limit", to=6.0), _CHAIN),
        ("unknown_output_routed", _put("mixers", "split_active_2way", "channels", "out", to=3),
         "active_baseline_routes_unknown_outputs"),
        ("non_limiter_drive_protection", _put("filters", "as_woofer_baseline_limiter", "type", to="Gain"), _CHAIN),
        ("tweeter_without_highpass", _put("pipeline", 3, "names", to=[
            "as_tweeter_delay", "as_tweeter_baseline_gain", "as_tweeter_baseline_limiter"]), _CHAIN),
        ("post_split_gain", _tail([0, 1], forged=_gain(60.0)), "active_output_gain_positive"),
        ("post_split_nan_gain", _tail([0, 1], forged=_gain(float("nan"))), "active_output_gain_positive"),
        ("post_limiter_peq", _tail([0, 1], forged=_peak(2000.0)), _TAIL),
        ("post_limiter_peq_on_a_quoted_channel", _tail(["0"], forged=_peak(2000.0)), _TAIL),
        ("rear_mute_gain_bool", _tail([0], as_out0_rear_pending_mute=_gain(False)), _TAIL),
        ("rear_mute_gain_string", _tail([0], as_out0_rear_pending_mute=_gain("0")), _TAIL),
        ("rear_mute_is_a_delay", _tail([0], as_out0_rear_pending_mute=_delay(1.0)), _TAIL),
        ("rear_mute_of_another_output", _tail([0], as_out1_rear_pending_mute=_gain(0.0, mute=True)), _TAIL),
        ("a_commission_trim", _tail([0], as_commission_trim=_gain(-3.0)), _TAIL),
        ("tweeter_boost_before_limiter",
         _before("as_tweeter_baseline_limiter", 3, "forged", _peak(100.0)), _CHAIN),
        ("delay_of_the_wrong_type", _put("filters", "as_tweeter_delay", to=_gain(-3.0)), _CHAIN),
        ("huge_integer_delay", _put("filters", "as_tweeter_delay", "parameters", "delay", to=10**400), _CHAIN),
        ("non_string_chain_name", _before("as_tweeter_baseline_limiter", 3, 123), _CHAIN),
        ("second_split_between", lambda payload: payload["pipeline"].insert(3, _SPLIT_AGAIN),
         "active_graph_mixer_sequence_invalid"),
        ("second_split_after", lambda payload: payload["pipeline"].append(_SPLIT_AGAIN),
         "active_graph_mixer_sequence_invalid"),
        ("limiter_before_the_split", _limiter_before_the_split, _ORDER),
        ("second_limiter", _tail([0], "as_woofer_baseline_limiter"), _ORDER),
        ("stacked_delays", _tail([0], forged_1=_delay(15.0), forged_2=_delay(15.0)), _CEILING),
        ("delay_plus_tail", _delay_and_tail, _CEILING),
        ("oversize_delay", _before("as_woofer_woofer_tweeter_lp", 2, "forged", _delay(30.0)), _CEILING),
        ("mismatched_crossover_pair",
         _put("filters", "as_tweeter_woofer_tweeter_hp", "parameters", "freq", to=1200.0),
         "active_output_crossover_pair_mismatch"),
    ]
])
def test_a_tampered_baseline_is_blocked(edit, code: str) -> None:
    _assert_tamper_is_blocked("mono", edit, code)


@pytest.mark.parametrize("edit", [
    pytest.param(_ungrouped_role, id="ungrouped"),
    pytest.param(_put("pipeline", 2, "channels", to=["0", "2"]), id="quoted"),
    pytest.param(_put("pipeline", 2, "channels", to=[0.9, 2.9]), id="fractional"),
    pytest.param(_put("pipeline", 2, "channels", to=[0, 0]), id="duplicate"),
])
def test_a_stereo_role_chain_must_stay_grouped_on_exact_channels(edit) -> None:
    _assert_tamper_is_blocked("stereo", edit, "active_output_driver_chain_not_grouped")


def _assert_tamper_is_blocked(layout: str, edit, code: str) -> None:
    base = _active_baseline_yaml(layout, 2)
    payload = yaml.safe_load(base)
    edit(payload)
    assert payload != yaml.safe_load(base)
    graph = classify_camilla_graph(
        topology=_active_topology(layout, "active_2_way"), text=_dump_baseline(base, payload))

    assert graph.allowed is False
    assert code in _baseline_codes(graph)


@pytest.mark.parametrize(
    "layout,mode,way",
    [
        ("mono", "active_2_way", 2),
        ("mono", "active_3_way", 3),
        ("stereo", "active_2_way", 2),
        ("stereo", "active_3_way", 3),
    ],
)
def test_baseline_with_preference_eq_stays_approved(layout, mode, way) -> None:
    # Stereo and 3-way matter: the classifier puts the pre-split preference names on outputs
    # 0 and 1 only, and that asymmetry does not show in mono 2-way.
    topology = _active_topology(layout, mode)
    prefs = (
        FilterSpec(name="pref_hs", biquad_type="Highshelf", freq=9000.0, gain=5.0),
        FilterSpec(name="pref_pk", biquad_type="Peaking", freq=120.0, gain=3.0, q=1.0),
    )

    graph = classify_camilla_graph(
        topology=topology,
        text=_active_baseline_yaml(layout, way, preference_filters=prefs),
    )

    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    assert graph.allowed is True


def test_baseline_preference_boost_rides_at_unity() -> None:
    # A boost adds no hidden attenuation; volume_limit 0.0 stays the clip guard.
    import re

    flat = _active_baseline_yaml("mono", 2)
    boosted = _active_baseline_yaml(
        "mono",
        2,
        preference_filters=(
            FilterSpec(name="pref_hs", biquad_type="Highshelf", freq=9000.0, gain=5.0),
            FilterSpec(name="pref_pk", biquad_type="Peaking", freq=120.0, gain=3.0, q=1.0),
        ),
    )

    def _headroom_db(text: str) -> float:
        match = re.search(
            r"active_baseline_headroom:\n\s+type: Gain\n\s+parameters: \{ gain: (-?\d+\.\d+)",
            text,
        )
        assert match is not None
        return float(match.group(1))

    assert _headroom_db(flat) == 0.0
    assert _headroom_db(boosted) == 0.0
    assert "volume_limit: 0.0" in boosted


def test_baseline_room_peqs_pre_split_and_boost_headroom_folds() -> None:
    import re

    room_peqs = (
        PeqFilter(freq=45.0, q=5.0, gain=2.0),
        PeqFilter(freq=80.0, q=6.0, gain=-4.0),
        PeqFilter(freq=120.0, q=4.0, gain=1.0),
    )
    text = _active_baseline_yaml("mono", 2, room_peqs=room_peqs)

    assert "room_peq_1:" in text and "room_peq_2:" in text
    assert "room_peq_3:" in text
    assert "room_headroom" not in text
    match = re.search(
        r"active_baseline_headroom:\n\s+type: Gain\n\s+parameters: \{ gain: (-?\d+\.\d+)",
        text,
    )
    assert match is not None
    assert float(match.group(1)) == -2.9355

    pipeline = text[text.index("\npipeline:"):]
    room_idx = pipeline.index("names: [room_peq_1, room_peq_2, room_peq_3]")
    headroom_idx = pipeline.index("names: [active_baseline_headroom]")
    mixer_idx = pipeline.index("type: Mixer")
    assert room_idx < headroom_idx < mixer_idx

    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=text
    )
    assert graph.allowed is True, graph.issues
    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME


def test_baseline_output_trim_folds_into_headroom_with_eq() -> None:
    import re

    def _headroom_db(text: str) -> float:
        match = re.search(
            r"active_baseline_headroom:\n\s+type: Gain\n\s+parameters: \{ gain: (-?\d+\.\d+)",
            text,
        )
        assert match is not None
        return float(match.group(1))

    prefs = (
        FilterSpec(name="pref_pk", biquad_type="Peaking", freq=2000.0, gain=2.0, q=1.0),
    )
    with_eq = _active_baseline_yaml("mono", 2, preference_filters=prefs, output_trim_db=4.0)
    assert _headroom_db(with_eq) == -4.0
    assert _headroom_db(with_eq) <= 0.0
    assert classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=with_eq
    ).allowed is True

    # The trim also applies with EQ flat. A trim gated on active filters would step the gain
    # when a band crosses the ±0.05 dB flat window. volume_limit stays the clip guard.
    flat_no_trim = _active_baseline_yaml("mono", 2)
    flat_with_trim = _active_baseline_yaml("mono", 2, output_trim_db=4.0)
    assert _headroom_db(flat_with_trim) == -4.0
    assert _headroom_db(flat_no_trim) == 0.0


def test_baseline_preference_step_is_before_split_mixer() -> None:
    yaml = _active_baseline_yaml(
        "mono",
        2,
        preference_filters=(
            FilterSpec(name="pref_pk", biquad_type="Peaking", freq=2000.0, gain=2.0, q=1.0),
        ),
    )
    pipeline = yaml[yaml.index("\npipeline:"):]
    assert pipeline.index("names: [pref_pk]") < pipeline.index("type: Mixer")


def test_baseline_without_preference_eq_is_byte_identical() -> None:
    base = _active_baseline_yaml("mono", 2)

    assert _active_baseline_yaml("mono", 2, preference_filters=()) == base


def test_an_all_flat_profile_still_emits_the_byte_identical_baseline() -> None:
    from jasper.sound.profile import ParametricBand, SoundProfile, build_sound_filters

    flat = SoundProfile(
        parametric_bands=(ParametricBand(freq_hz=1000.0, gain_db=0.0, q=1.0),),
    )

    assert build_sound_filters(flat) == ()
    assert _active_baseline_yaml(
        "mono", 2, preference_filters=build_sound_filters(flat)
    ) == _active_baseline_yaml("mono", 2)


def test_the_emitter_emits_the_bands_it_is_given() -> None:
    """The LIVE draft depends on this: a neutral slot must survive to the graph."""
    near_zero = (
        FilterSpec(name="pref_noop", biquad_type="Peaking", freq=1000.0, gain=0.0, q=1.0),
    )

    emitted = _active_baseline_yaml("mono", 2, preference_filters=near_zero)

    assert "pref_noop" in emitted


def test_unparseable_active_candidate_is_rejected() -> None:
    # The classifier keys on the mixer name, not on a full parse, so a malformed body reaches
    # this contract's own parse.
    topology = _active_topology("mono", "active_2_way")
    text = "mixers:\n  split_active_2way:\nfilters: {unterminated\n"

    graph = classify_camilla_graph(topology=topology, text=text)

    assert graph.allowed is False
    assert "camilla_yaml_unparseable" in {issue["code"] for issue in graph.issues}


def test_non_object_active_candidate_is_rejected() -> None:
    topology = _active_topology("mono", "active_2_way")
    text = "# split_active_2way\n- a\n- b\n"

    graph = classify_camilla_graph(topology=topology, text=text)

    assert graph.allowed is False
    assert "camilla_yaml_not_object" in {issue["code"] for issue in graph.issues}


def test_subwoofer_topology_is_roleful_and_fails_closed() -> None:
    topology = _subwoofer_topology()
    contract = classify_output_contract(topology)
    graph = classify_camilla_graph(topology=topology, text=_flat_yaml())

    assert contract.classification == CONTRACT_SUBWOOFER_PRESENT
    assert contract.requires_roleful_graph is True
    assert graph.allowed is False


_BOOT_GRAPHS = {
    "flat": lambda: _flat_yaml(),
    "unproved_split": _unproved_split_yaml,
    "approved": lambda: _active_baseline_yaml("mono", 2),
    "headroom_unproven": lambda: _under_charged_boosted_baseline(),
    "driver_domain": lambda: _driver_domain_yaml("mono", 2),
    "parked": lambda: build_parked_muted_graph(_active_topology("mono", "active_2_way"))[0],
}


@pytest.mark.parametrize(
    ("layout", "applied", "loaded", "status", "selected"),
    [
        ("active", None, "missing", "parked_muted", "parked"),
        ("active", None, "flat", "parked_muted", "parked"),
        ("active", None, "unproved_split", "parked_muted", "parked"),
        ("active", None, "driver_domain", "parked_muted", "parked"),
        ("active", None, "parked", "parked_muted", "parked"),
        ("active", None, "headroom_unproven", "blocked", None),
        ("active", None, "approved", "preserve_current", "loaded"),
        ("active", "approved", "missing", "select_active_baseline", "applied"),
        ("active", "approved", "flat", "select_active_baseline", "applied"),
        ("active", "approved", "unproved_split", "select_active_baseline", "applied"),
        ("active", "approved", "parked", "select_active_baseline", "applied"),
        ("active", "approved", "approved", "preserve_current", "loaded"),
        ("active", "headroom_unproven", "unproved_split", "blocked", None),
        ("active", "headroom_unproven", "parked", "blocked", None),
        ("active", "unproved_split", "unproved_split", "parked_muted", "parked"),
        ("active", "driver_domain", "missing", "parked_muted", "parked"),
        ("active", "missing", "missing", "parked_muted", "parked"),
        ("passive", None, "missing", "select_flat", "flat"),
        ("passive", None, "flat", "preserve_current", "loaded"),
        ("passive", None, "parked", "select_flat", "flat"),
        ("passive", None, "unproved_split", "select_flat", "flat"),
        ("passive", "approved", "approved", "select_flat", "flat"),
        ("unconfigured", None, "flat", "parked_muted", "parked"),
        ("unconfigured", "approved", "approved", "parked_muted", "parked"),
    ],
)
def test_boot_graph_decision_table(
    tmp_path: Path,
    layout: str,
    applied: str | None,
    loaded: str,
    status: str,
    selected: str | None,
) -> None:
    """The parked graph is the only silent graph a box may boot (ADR-0504)."""
    paths = {name: tmp_path / f"{name}.yml" for name in ("loaded", "applied", "flat", "parked")}
    paths["flat"].write_text(_flat_yaml(), encoding="utf-8")
    for name, kind in (("loaded", loaded), ("applied", applied)):
        if kind in _BOOT_GRAPHS:
            paths[name].write_text(_BOOT_GRAPHS[kind](), encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {paths['loaded']}\n", encoding="utf-8")

    decision = safe_graph_for_current_topology(
        {
            "active": lambda: _active_topology("mono", "active_2_way"),
            "passive": _full_range_stereo,
            "unconfigured": lambda: _topology([]),
        }[layout](),
        statefile_path=statefile,
        flat_config_path=paths["flat"],
        parked_config_path=paths["parked"],
        **_write_authority(tmp_path, applied_config=paths["applied"] if applied else None),
    )

    assert decision.status == status
    assert decision.selected_config_path == (str(paths[selected]) if selected else None)


def test_safe_graph_decision_preserves_approved_active_baseline(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    current_path = tmp_path / "active_speaker_baseline.yml"
    current_path.write_text(_active_baseline_yaml("mono", 2), encoding="utf-8")

    decision = safe_graph_for_current_topology(
        topology,
        current_config_path=current_path,
        **_write_authority(tmp_path),
    )

    assert decision.status == "preserve_current"
    assert decision.current_graph is not None
    assert decision.current_graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    assert decision.selected_config_path == str(current_path)


def test_safe_graph_decision_parks_active_topology_without_an_approved_graph(
    tmp_path: Path,
) -> None:
    # The deploy succeeds and the speaker holds silence (#2135).
    topology = _active_topology("mono", "active_2_way")
    flat_path = tmp_path / "outputd-cutover.yml"
    flat_path.write_text(_flat_yaml(), encoding="utf-8")
    parked_path = tmp_path / "active_speaker_parked.yml"

    decision = safe_graph_for_current_topology(
        topology,
        current_config_path=flat_path,
        flat_config_path=flat_path,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )

    assert decision.status == PARKED_MUTED_STATUS
    assert decision.ok is True
    assert decision.selected_config_path == str(parked_path)
    # Parking does not relax the refusal of a flat graph for a roleful topology.
    assert decision.current_graph is not None
    assert decision.current_graph.allowed is False
    assert decision.issues == ()


def test_statefile_repair_preserves_existing_volume_and_mute(tmp_path: Path) -> None:
    topology = _full_range_stereo()
    current = tmp_path / "missing.yml"
    flat = tmp_path / "outputd-cutover.yml"
    flat.write_text(_flat_yaml(), encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(
        f"config_path: {current}\n"
        "mute:\n"
        "- true\n"
        "- false\n"
        "volume: -20.0\n",
        encoding="utf-8",
    )
    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        flat_config_path=flat,
        **_write_authority(tmp_path),
    )

    assert apply_safe_graph_decision_to_statefile(
        decision,
        statefile_path=statefile,
    ) is True
    repaired = statefile.read_text(encoding="utf-8")
    assert f"config_path: {flat}" in repaired
    assert "volume: -20.0" in repaired
    assert "- true" in repaired


@pytest.mark.parametrize(
    "graph_kind",
    ["flat", "approved_active"],
)
def test_preserve_current_uses_exact_persisted_boot_snapshot(
    monkeypatch,
    tmp_path: Path,
    graph_kind: str,
) -> None:
    proved = tmp_path / f"proved-{graph_kind}.yml"
    authority = _write_authority(tmp_path)
    if graph_kind == "flat":
        topology = _full_range_stereo()
        proved.write_text(_flat_yaml(), encoding="utf-8")
    else:
        topology = _active_topology("mono", "active_2_way")
        proved.write_text(_active_baseline_yaml("mono", 2), encoding="utf-8")

    stale = tmp_path / "stale-preliminary.yml"
    stale.write_text(_flat_yaml(), encoding="utf-8")
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(
        f"config_path: {stale}\n"
        "volume: -20.0\n"
        "mute:\n"
        "- true\n"
        "- false\n",
        encoding="utf-8",
    )
    real_classify = graph_selector.classify_bass_extension_graph
    switched = False

    def switch_selector_before_canonical_proof(*args, **kwargs):
        nonlocal switched
        if kwargs.get("evidence_source") == "persisted_boot" and not switched:
            switched = True
            statefile.write_text(
                f"config_path: {proved}\n"
                "volume: -20.0\n"
                "mute:\n"
                "- true\n"
                "- false\n",
                encoding="utf-8",
            )
        return real_classify(*args, **kwargs)

    monkeypatch.setattr(
        graph_selector,
        "classify_bass_extension_graph",
        switch_selector_before_canonical_proof,
    )
    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        consider_applied_baseline=False,
        **authority,
    )

    assert switched is True
    assert decision.status == "preserve_current"
    assert decision.current_graph is not None
    assert decision.current_graph.config_path == str(proved)
    assert decision.selected_config_path == str(proved)
    statefile_after_proof = statefile.read_bytes()
    assert apply_safe_graph_decision_to_statefile(
        decision,
        statefile_path=statefile,
    ) is False
    assert statefile.read_bytes() == statefile_after_proof


# A flat full-range graph must not reach a protected tweeter. This is the shared predicate;
# its callers own the refusal policy.


@pytest.mark.parametrize("layout", ["mono", "stereo"])
def test_flat_program_graph_blocked_for_an_active_tweeter(layout: str) -> None:
    block = flat_program_graph_block(_active_topology(layout, "active_2_way"))
    assert block is not None
    code, detail = block
    assert code == FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER
    assert "tweeter" in detail


def test_flat_program_graph_allowed_for_full_range_stereo() -> None:
    assert flat_program_graph_block(_full_range_stereo()) is None


def test_flat_program_graph_is_blocked_for_unconfigured_topology() -> None:
    block = flat_program_graph_block(_topology([]))
    assert block is not None and block[0] == FLAT_PROGRAM_GRAPH_UNCONFIGURED


def test_flat_program_graph_is_blocked_for_subwoofer_only_topology() -> None:
    # Flat playback needs an explicit passive main layout, not just no protected tweeter.
    block = flat_program_graph_block(_subwoofer_topology())
    assert block is not None and block[0] == FLAT_PROGRAM_GRAPH_NOT_AUTHORIZED


def test_flat_program_graph_fail_closed_on_corrupt_topology(
    tmp_path: Path, monkeypatch
) -> None:
    corrupt = tmp_path / "output_topology.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(corrupt))

    block = flat_program_graph_block()
    assert block is not None and block[0] == FLAT_PROGRAM_GRAPH_NOT_AUTHORIZED


_DRIVER_DOMAIN_CASES = [
    (layout, way, channel)
    for layout in ("mono", "stereo")
    for way in (2, 3)
    for channel in ("left", "right", "mono")
]


@pytest.mark.parametrize("layout,way,channel", _DRIVER_DOMAIN_CASES)
def test_driver_domain_baseline_allowed(layout: str, way: int, channel: str) -> None:
    topology = _active_topology(layout, f"active_{way}_way")
    graph = classify_camilla_graph(
        topology=topology, text=_driver_domain_yaml(layout, way, channel=channel)
    )
    assert graph.allowed, graph.issues
    assert graph.classification == GRAPH_DRIVER_DOMAIN_BASELINE
    assert graph.details["driver_domain_candidate"] is True


def test_driver_domain_pair_trim_is_allowed_and_non_positive() -> None:
    text = _driver_domain_yaml("mono", 2, pair_trim_db=3.5)
    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=text,
    )
    assert graph.allowed, graph.issues
    assert "pair_balance_trim" in text
    assert "parameters: { gain: -3.5000" in text
    assert "active_baseline_headroom" not in text


def test_driver_domain_pair_trim_zero_gain_stage_is_still_emitted() -> None:
    """The live balance path patches this stable filter, including at center."""
    text = _driver_domain_yaml("mono", 2, pair_trim_db=0.0)
    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=text,
    )

    assert graph.allowed, graph.issues
    assert "pair_balance_trim" in text
    assert "parameters: { gain: -0.0000" in text


def test_driver_domain_pair_trim_positive_gain_is_rejected() -> None:
    text = _driver_domain_yaml("mono", 2, pair_trim_db=3.5)
    tampered = text.replace("gain: -3.5000", "gain: 3.5000")

    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=tampered,
    )

    assert graph.allowed is False
    assert any(
        i.get("code") == "active_driver_domain_pair_trim_invalid"
        for i in graph.issues
    )


def test_driver_domain_pair_trim_after_split_is_rejected() -> None:
    text = _driver_domain_yaml("mono", 2, pair_trim_db=3.5)
    trim_step = (
        "  - type: Filter\n"
        "    channels: [0, 1]\n"
        "    names: [pair_balance_trim]\n"
    )
    split_step = (
        "  - type: Mixer\n"
        "    name: split_active_2way\n"
    )
    tampered = text.replace(trim_step + split_step, split_step + trim_step)

    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=tampered,
    )

    assert graph.allowed is False
    assert any(
        i.get("code") == "active_driver_domain_pair_trim_invalid"
        for i in graph.issues
    )


def test_driver_domain_rejects_injected_program_prefix() -> None:
    text = _driver_domain_yaml("mono", 2)
    bad = text.replace(
        "filters:\n",
        "filters:\n"
        "  active_baseline_headroom:\n"
        "    type: Gain\n"
        "    parameters: { gain: -12.0000, inverted: false, mute: false }\n",
    ).replace(
        "pipeline:\n",
        "pipeline:\n"
        "  - type: Filter\n    channels: [0, 1]\n    names: [active_baseline_headroom]\n",
    )
    graph = classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=bad)
    assert not graph.allowed
    assert "active_driver_domain_program_prefix_present" in {i["code"] for i in graph.issues}


def test_driver_domain_rejects_injected_room_peq_prefix() -> None:
    text = _driver_domain_yaml("mono", 2)
    bad = text.replace(
        "filters:\n",
        "filters:\n"
        "  room_peq_1:\n"
        "    type: Biquad\n"
        "    parameters:\n"
        "      type: Peaking\n"
        "      freq: 80.0000\n"
        "      q: 4.0000\n"
        "      gain: 2.0000\n",
    ).replace(
        "pipeline:\n",
        "pipeline:\n"
        "  - type: Filter\n    channels: [0, 1]\n    names: [room_peq_1]\n",
    )
    graph = classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=bad)
    codes = {i["code"] for i in graph.issues}
    assert not graph.allowed
    assert "active_driver_domain_room_peq_present" in codes
    assert "active_driver_domain_program_filter_step_present" in codes


def test_driver_domain_rejects_arbitrary_program_domain_filter_step() -> None:
    text = _driver_domain_yaml("mono", 2)
    bad = text.replace(
        "filters:\n",
        "filters:\n"
        "  pref_pk:\n"
        "    type: Biquad\n"
        "    parameters:\n"
        "      type: Peaking\n"
        "      freq: 1200.0000\n"
        "      q: 1.0000\n"
        "      gain: 3.0000\n",
    ).replace(
        "pipeline:\n",
        "pipeline:\n"
        "  - type: Filter\n    channels: [0, 1]\n    names: [pref_pk]\n",
    )
    graph = classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=bad)
    codes = {i["code"] for i in graph.issues}
    assert not graph.allowed
    assert "active_driver_domain_program_filter_step_present" in codes


def test_driver_domain_rejects_channel_select_after_split() -> None:
    text = _driver_domain_yaml("mono", 2)
    valid_prefix = (
        "  - type: Mixer\n    name: channel_select\n"
        "  - type: Filter\n    channels: [0, 1]\n    names: [pair_balance_trim]\n"
        "  - type: Mixer\n    name: split_active_2way\n"
    )
    swapped = text.replace(
        valid_prefix,
        "  - type: Mixer\n    name: split_active_2way\n"
        "  - type: Mixer\n    name: channel_select\n"
        "  - type: Filter\n    channels: [0, 1]\n    names: [pair_balance_trim]\n",
    )
    assert swapped != text
    graph = classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=swapped)
    assert not graph.allowed
    assert "active_driver_domain_channel_select_after_split" in {i["code"] for i in graph.issues}


def test_driver_domain_rejects_missing_channel_select() -> None:
    text = _driver_domain_yaml("mono", 2)
    missing = text.replace("  - type: Mixer\n    name: channel_select\n", "")
    graph = classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=missing)
    assert not graph.allowed
    assert "active_driver_domain_channel_select_missing" in {i["code"] for i in graph.issues}


def test_driver_domain_not_persistable_as_solo_fallback(tmp_path: Path) -> None:
    # A follower graph must never become the deploy or restart fallback of a solo speaker.
    config = tmp_path / "follower.yml"
    config.write_text(_driver_domain_yaml("mono", 2), encoding="utf-8")
    parked = tmp_path / "active_speaker_parked.yml"
    decision = safe_graph_for_current_topology(
        _active_topology("mono", "active_2_way"),
        current_config_path=str(config),
        preferred_config_path=str(config),
        parked_config_path=parked,
        **_write_authority(tmp_path, applied_config=config),
    )
    assert decision.selected_config_path != str(config)
    assert decision.status == PARKED_MUTED_STATUS
    assert decision.selected_config_path == str(parked)


# The program bake has no DAC attached, so no topology can make it over-drive a driver. The
# exemption keys on the File sink, never on the source marker: a flat ALSA graph for a
# roleful topology stays blocked.


def _program_bake_yaml(**kw) -> str:
    profile = SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=6.0))
    return emit_active_speaker_program_bake_config(profile, **kw)


_FILE_PLAYBACK_BLOCK = (
    "  playback:\n"
    "    type: File\n"
    "    channels: 2\n"
    '    filename: "/run/jasper-snapserver/snapfifo"\n'
    "    format: S16_LE"
)
_ALSA_PLAYBACK_BLOCK = (
    "  playback:\n"
    "    type: Alsa\n"
    "    channels: 2\n"
    '    device: "jts_ring_playback"\n'
    "    format: S16_LE"
)


def _swap_file_sink_for_alsa(text: str) -> str:
    # The smallest change that turns the safe pipe bake into full range at the DAC.
    assert _FILE_PLAYBACK_BLOCK in text
    return text.replace(_FILE_PLAYBACK_BLOCK, _ALSA_PLAYBACK_BLOCK, 1)


@pytest.mark.parametrize("layout,mode", [
    ("mono", "active_2_way"),
    ("mono", "active_3_way"),
    ("stereo", "active_2_way"),
    ("stereo", "active_3_way"),
])
def test_program_bake_allowed_even_under_tweeter_topology(layout, mode) -> None:
    topology = _active_topology(layout, mode)
    graph = classify_camilla_graph(topology=topology, text=_program_bake_yaml())
    assert graph.allowed, graph.issues
    assert graph.classification == GRAPH_PROGRAM_BAKE_PIPE
    assert graph.details["program_bake_pipe"] is True


def test_program_bake_is_file_shaped_no_layer_a_rate_adjust_off() -> None:
    # These properties make the File-sink exemption sound.
    text = _program_bake_yaml()
    assert "    type: File\n" in text
    assert "enable_rate_adjust: false" in text
    assert "split_active_" not in text
    assert "active_baseline_headroom" not in text


def test_program_bake_alsa_sink_under_tweeter_topology_still_blocked() -> None:
    topology = _active_topology("mono", "active_2_way")
    alsa_flat = _swap_file_sink_for_alsa(_program_bake_yaml())
    graph = classify_camilla_graph(topology=topology, text=alsa_flat)
    assert graph.allowed is False
    assert "flat_full_range_graph_illegal_for_roleful_topology" in {
        i["code"] for i in graph.issues
    }


def test_program_bake_exemption_keys_on_file_not_marker() -> None:
    topology = _active_topology("mono", "active_2_way")
    marker_but_alsa = _swap_file_sink_for_alsa(_program_bake_yaml())
    assert f"# Source: {ACTIVE_PROGRAM_BAKE_SOURCE}" in marker_but_alsa
    graph = classify_camilla_graph(topology=topology, text=marker_but_alsa)
    assert graph.allowed is False


def test_program_bake_source_marker_matches_verifier() -> None:
    # The verifier routes on this exact header; with any other text the exemption never fires.
    text = _program_bake_yaml()
    source_line = next(
        line for line in text.splitlines() if line.startswith("# Source:")
    )
    assert source_line.split("# Source:")[1].strip() == ACTIVE_PROGRAM_BAKE_SOURCE


def test_program_bake_safe_with_no_topology_configured() -> None:
    topology = OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "bench",
        "name": "Bench speaker",
        "status": "draft",
        "hardware": {
            "device_id": "hifiberry_dac8x",
            "device_label": "HiFiBerry DAC8x",
            "physical_output_count": 8,
            "card_id": "DAC8",
        },
        "speaker_groups": [],
        "routing": {},
    })
    graph = classify_camilla_graph(topology=topology, text=_program_bake_yaml())
    assert graph.allowed is True
    assert graph.classification == GRAPH_PROGRAM_BAKE_PIPE


def test_program_bake_not_selectable_as_solo_graph(tmp_path: Path) -> None:
    # The bake feeds the snapserver FIFO, not the DAC, so it would leave a solo speaker silent.
    # The flat path is missing, so only a wrong preserve_current could select the bake.
    topology = _full_range_mono()
    config = tmp_path / "grouping_leader.yml"
    config.write_text(_program_bake_yaml(), encoding="utf-8")
    decision = safe_graph_for_current_topology(
        topology,
        current_config_path=str(config),
        preferred_config_path=str(config),
        flat_config_path=str(tmp_path / "no-such-outputd.yml"),
        **_write_authority(tmp_path, applied_config=config),
    )
    assert decision.selected_config_path != str(config)
    assert decision.status != "preserve_current"


# A roleful topology with no approved graph parks (#2135). The parked graph has two
# independent proofs of silence: a File sink and a hard mute on each output.


def _innomaker_active_2way() -> OutputTopology:
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "jts5",
        "name": "JTS5",
        "status": "draft",
        "hardware": {
            "device_id": "innomaker_hifi_amp_pro",
            "device_label": "InnoMaker HiFi AMP Pro",
            "physical_output_count": 2,
            "card_id": "sndrpihifiberry",
        },
        "speaker_groups": [{
            "id": "mono",
            "label": "Mono speaker",
            "kind": "mono",
            "mode": "active_2_way",
            "channels": [
                {
                    "role": "woofer",
                    "physical_output_index": 0,
                    "identity_verified": True,
                },
                {
                    "role": "tweeter",
                    "physical_output_index": 1,
                    "identity_verified": True,
                    "startup_muted": True,
                    "protection_required": True,
                },
            ],
        }],
        "routing": {"mono_group_id": "mono"},
    })


@pytest.mark.parametrize(
    ("topology", "expected_outputs"),
    [
        (_active_topology("mono", "active_2_way"), 2),
        (_active_topology("stereo", "active_3_way"), 6),
        (_innomaker_active_2way(), 2),
    ],
)
def test_parked_graph_mutes_every_output_and_never_touches_a_dac(
    topology: OutputTopology,
    expected_outputs: int,
) -> None:
    text, graph = build_parked_muted_graph(topology)

    assert text is not None
    assert graph.allowed is True
    assert graph.classification == GRAPH_PARKED_ALL_MUTED

    payload = yaml.safe_load(text)
    # Proof 1: no DAC is attached.
    assert payload["devices"]["playback"]["type"] == "File"
    assert payload["devices"]["playback"]["filename"] == "/dev/null"
    assert payload["devices"]["playback"]["channels"] == expected_outputs
    # Proof 2: a hard mute, fed at the -120 dB floor so a defeated mute is still inaudible.
    filters = payload["filters"]
    assert len(filters) == expected_outputs
    for index in range(expected_outputs):
        params = filters[f"as_out{index}_commission_mute"]["parameters"]
        assert params["mute"] is True
        assert params["gain"] == STARTUP_MUTE_GAIN_DB
    for dest in payload["mixers"]["parked_silence"]["mapping"]:
        for source in dest["sources"]:
            assert source["gain"] == STARTUP_MUTE_GAIN_DB
    assert not any("crossover" in name or "_hp" in name for name in filters)
    # The project volume ceiling is untouched.
    assert payload["devices"]["volume_limit"] == 0.0


def _reserialise_parked(text: str, payload: dict) -> str:
    """``yaml.safe_dump`` drops the ``# Source:`` header that the classifier reads."""
    header = text.split("\ndevices:", 1)[0]
    return header + "\n" + yaml.safe_dump(payload, sort_keys=False)


def test_parked_verifier_refuses_an_unmuted_route() -> None:
    topology = _active_topology("mono", "active_2_way")
    text, graph = build_parked_muted_graph(topology)
    assert graph.allowed is True

    payload = yaml.safe_load(text)
    payload["filters"]["as_out1_commission_mute"]["parameters"]["mute"] = False
    mutated = classify_camilla_graph(
        topology=topology,
        text=_reserialise_parked(text, payload),
    )

    assert mutated.allowed is False
    assert mutated.classification == GRAPH_UNSAFE
    assert "parked_graph_output_not_muted" in {i["code"] for i in mutated.issues}


def test_parked_verifier_refuses_a_dac_sink() -> None:
    topology = _active_topology("mono", "active_2_way")
    text, _graph = build_parked_muted_graph(topology)

    payload = yaml.safe_load(text)
    payload["devices"]["playback"] = {
        "type": "Alsa",
        "channels": 2,
        "device": "outputd_active_content_playback",
        "format": "S16_LE",
    }
    mutated = classify_camilla_graph(
        topology=topology,
        text=_reserialise_parked(text, payload),
    )

    assert mutated.allowed is False
    assert "parked_graph_sink_not_file" in {i["code"] for i in mutated.issues}


def test_parked_verifier_refuses_a_second_mixer_after_the_mutes() -> None:
    topology = _active_topology("mono", "active_2_way")
    text, _graph = build_parked_muted_graph(topology)

    payload = yaml.safe_load(text)
    payload["pipeline"].append({"type": "Mixer", "name": "parked_silence"})
    mutated = classify_camilla_graph(
        topology=topology,
        text=_reserialise_parked(text, payload),
    )

    assert mutated.allowed is False
    assert "parked_graph_pipeline_shape" in {i["code"] for i in mutated.issues}


def test_parked_verifier_refuses_a_graph_narrower_than_the_topology() -> None:
    topology = _active_topology("mono", "active_2_way")
    text, _graph = build_parked_muted_graph(topology)

    payload = yaml.safe_load(text)
    payload["devices"]["playback"]["channels"] = 1
    payload["pipeline"] = payload["pipeline"][:-1]
    del payload["filters"]["as_out1_commission_mute"]
    mutated = classify_camilla_graph(
        topology=topology,
        text=_reserialise_parked(text, payload),
    )

    assert mutated.allowed is False
    assert "parked_graph_width_too_narrow" in {i["code"] for i in mutated.issues}


def test_parked_emitter_gate_refuses_before_the_graph_leaves_the_emitter() -> None:
    from jasper.active_speaker.graph.emit.gates import _assert_parked_outputs_muted

    text, _graph = build_parked_muted_graph(_active_topology("mono", "active_2_way"))
    _assert_parked_outputs_muted(yaml.safe_load(text), 2)

    with pytest.raises(ActiveSpeakerConfigError, match="left outputs unmuted"):
        _assert_parked_outputs_muted(yaml.safe_load(text.replace("mute: true", "mute: false")), 2)


def test_parked_statefile_write_reproves_and_survives_volume_and_restart(
    tmp_path: Path,
) -> None:
    """The mute is a filter in the config, not a volume slot in the statefile."""
    topology = _active_topology("mono", "active_2_way")
    parked_path = tmp_path / "active_speaker_parked.yml"
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(
        "config_path: /var/lib/camilladsp/configs/stale.yml\n"
        "mute:\n- false\n- false\nvolume:\n- 0.0\n- 0.0\n",
        encoding="utf-8",
    )

    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )
    assert decision.status == PARKED_MUTED_STATUS
    assert apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=topology
    ) is True

    persisted = yaml.safe_load(statefile.read_text(encoding="utf-8"))
    assert persisted["config_path"] == str(parked_path)
    # Unmuted at 0 dB: the loudest state that the statefile can express.
    assert persisted["mute"] == [False, False]
    assert persisted["volume"] == [0.0, 0.0]
    reloaded = classify_camilla_graph(
        topology=topology,
        text=parked_path.read_text(encoding="utf-8"),
        config_path=str(parked_path),
    )
    assert reloaded.allowed is True
    assert reloaded.classification == GRAPH_PARKED_ALL_MUTED


def test_parked_statefile_write_repairs_a_missing_parked_config(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    parked_path = tmp_path / "active_speaker_parked.yml"
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {parked_path}\n", encoding="utf-8")

    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )
    assert apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=topology
    ) is False
    assert parked_path.exists()


def test_parked_write_refuses_a_config_camilladsp_rejects(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A graph that CamillaDSP cannot load would put it in a crash loop."""
    from jasper.camilla.apply import CamillaConfigValidationResult, ValidationStatus
    import jasper.camilla.apply as dsp_apply_mod

    topology = _active_topology("mono", "active_2_way")
    parked_path = tmp_path / "active_speaker_parked.yml"
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text("config_path: /nonexistent.yml\n", encoding="utf-8")
    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )
    assert decision.status == PARKED_MUTED_STATUS

    monkeypatch.setattr(
        dsp_apply_mod,
        "validate_camilla_config",
        lambda path: CamillaConfigValidationResult(
            status=ValidationStatus.INVALID_CONFIG,
            path=str(path),
            error="mixer channel count mismatch",
        ),
    )
    with pytest.raises(ActiveSpeakerConfigError, match="failed CamillaDSP"):
        apply_safe_graph_decision_to_statefile(
            decision, statefile_path=statefile, topology=topology
        )

    assert not parked_path.exists()
    assert not list(tmp_path.glob(".*.check"))
    assert "config_path: /nonexistent.yml" in statefile.read_text(encoding="utf-8")


def test_passive_topology_still_takes_the_flat_cutover_not_parked(
    tmp_path: Path,
) -> None:
    flat_path = tmp_path / "outputd-cutover.yml"
    flat_path.write_text(_flat_yaml(), encoding="utf-8")

    decision = safe_graph_for_current_topology(
        _full_range_stereo(),
        current_config_path=tmp_path / "missing.yml",
        flat_config_path=flat_path,
        parked_config_path=tmp_path / "active_speaker_parked.yml",
        **_write_authority(tmp_path),
    )

    assert decision.status == "select_flat"
    assert decision.selected_config_path == str(flat_path)


def test_parked_graph_is_not_an_outputd_endpoint() -> None:
    """outputd must not open the DAC's active lane for a File-sink parked graph."""
    assert GRAPH_PARKED_ALL_MUTED not in OUTPUTD_ENDPOINT_GRAPH_CLASSIFICATIONS


def test_active_graph_is_parked_reads_provenance_not_the_filename(
    tmp_path: Path,
) -> None:
    text, _graph = build_parked_muted_graph(_active_topology("mono", "active_2_way"))
    renamed = tmp_path / "something_else.yml"
    renamed.write_text(text, encoding="utf-8")
    impostor = tmp_path / "active_speaker_parked.yml"
    impostor.write_text(_flat_yaml(), encoding="utf-8")

    assert active_graph_is_parked(renamed) is True
    assert active_graph_is_parked(impostor) is False
    assert active_graph_is_parked(tmp_path / "missing.yml") is False
    assert active_graph_is_parked(None) is False


def test_explicit_passive_layout_exits_the_parked_reset_state(tmp_path: Path) -> None:
    parked_path = tmp_path / "active_speaker_parked.yml"
    text, graph = build_parked_muted_graph(
        _active_topology("mono", "active_2_way"), config_path=parked_path
    )
    assert graph.allowed
    parked_path.write_text(text, encoding="utf-8")
    flat_path = tmp_path / "outputd-cutover.yml"
    flat_path.write_text(_flat_yaml(), encoding="utf-8")

    decision = safe_graph_for_current_topology(
        _full_range_stereo(),
        current_config_path=parked_path,
        flat_config_path=flat_path,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )
    assert decision.status == "select_flat"
    assert decision.selected_config_path == str(flat_path)


@pytest.mark.parametrize(
    ("label", "mutate", "code"),
    [
        (
            "gain_appended_as_extra_step",
            lambda p: (
                p["filters"].__setitem__(
                    "boom", {"type": "Gain", "parameters": {"gain": 240.0, "mute": False}}
                ),
                p["pipeline"].append(
                    {"type": "Filter", "channels": [1], "names": ["boom"]}
                ),
            ),
            "parked_graph_pipeline_shape",
        ),
        (
            # CamillaDSP runs a step's filters in order, so a gain after the mute re-amplifies it.
            "gain_injected_after_the_mute_in_one_step",
            lambda p: (
                p["filters"].__setitem__(
                    "boom", {"type": "Gain", "parameters": {"gain": 240.0, "mute": False}}
                ),
                p["pipeline"][2].__setitem__(
                    "names", ["as_out1_commission_mute", "boom"]
                ),
            ),
            "parked_graph_pipeline_shape",
        ),
        (
            # A Dither step generates signal into a muted channel.
            "dither_appended_generates_signal",
            lambda p: (
                p["filters"].__setitem__(
                    "dith", {"type": "Dither", "parameters": {"type": "Simple", "bits": 16}}
                ),
                p["pipeline"].append(
                    {"type": "Filter", "channels": [1], "names": ["dith"]}
                ),
            ),
            "parked_graph_pipeline_shape",
        ),
        (
            "mute_steps_reordered",
            lambda p: p["pipeline"].__setitem__(
                slice(1, 3), [p["pipeline"][2], p["pipeline"][1]]
            ),
            "parked_graph_pipeline_shape",
        ),
        (
            "one_mute_step_dropped",
            lambda p: p["pipeline"].pop(),
            "parked_graph_pipeline_shape",
        ),
    ],
)
def test_parked_verifier_admits_nothing_after_the_mutes(
    label: str,
    mutate,
    code: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    text, base = build_parked_muted_graph(topology)
    assert base.allowed is True

    payload = yaml.safe_load(text)
    mutate(payload)
    mutated = classify_camilla_graph(
        topology=topology, text=_reserialise_parked(text, payload)
    )

    assert mutated.allowed is False, label
    assert code in {issue["code"] for issue in mutated.issues}, label


def test_parked_decision_emits_no_event_until_something_is_written(
    tmp_path: Path,
    caplog,
) -> None:
    import logging

    topology = _active_topology("mono", "active_2_way")
    parked_path = tmp_path / "active_speaker_parked.yml"
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text("config_path: /nonexistent.yml\n", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="jasper.active_speaker.tune.apply.select"):
        decision = safe_graph_for_current_topology(
            topology,
            statefile_path=statefile,
            parked_config_path=parked_path,
            **_write_authority(tmp_path),
        )
    assert decision.status == PARKED_MUTED_STATUS
    assert not event_records(caplog, "active_speaker.runtime_graph")

    with caplog.at_level(logging.INFO, logger="jasper.active_speaker.tune.apply.select"):
        apply_safe_graph_decision_to_statefile(
            decision, statefile_path=statefile, topology=topology
        )
    # A literal, not PARKED_MUTED_STATUS: journal greps depend on this value.
    assert event_fields(caplog, "active_speaker.runtime_graph")["decision"] == "parked_muted"


def test_parked_materialise_is_a_noop_when_the_bytes_already_match(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import jasper.camilla.apply as dsp_apply_mod

    topology = _active_topology("mono", "active_2_way")
    parked_path = tmp_path / "active_speaker_parked.yml"
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text("config_path: /nonexistent.yml\n", encoding="utf-8")
    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )

    validations: list[str] = []
    real_validate = dsp_apply_mod.validate_camilla_config
    monkeypatch.setattr(
        dsp_apply_mod,
        "validate_camilla_config",
        lambda path: (validations.append(str(path)), real_validate(path))[1],
    )

    apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=topology
    )
    assert len(validations) == 1
    first_inode = parked_path.stat().st_ino

    apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=topology
    )
    assert len(validations) == 1, "second apply revalidated identical bytes"
    assert parked_path.stat().st_ino == first_inode
    assert not list(tmp_path.glob(".*check*"))


def _topology_with_unmuted_tweeter() -> OutputTopology:
    topology = _active_topology("mono", "active_2_way")
    return replace(
        topology,
        speaker_groups=tuple(
            replace(
                group,
                channels=tuple(
                    replace(channel, startup_muted=False)
                    if channel.role == "tweeter"
                    else channel
                    for channel in group.channels
                ),
            )
            for group in topology.speaker_groups
        ),
    )


def test_parked_path_reports_each_topology_issue_exactly_once(
    tmp_path: Path,
) -> None:
    broken = _topology_with_unmuted_tweeter()
    decision = safe_graph_for_current_topology(
        broken,
        statefile_path=tmp_path / "outputd-statefile.yml",
        parked_config_path=tmp_path / "active_speaker_parked.yml",
        **_write_authority(tmp_path),
    )

    assert decision.status == PARKED_MUTED_STATUS
    codes = collections.Counter(issue["code"] for issue in decision.issues)
    assert codes["tweeter_must_start_muted"] == 1
    # Once: the parked verifier prepends the same contract issues a second time.
    assert len(decision.issues) == len(set(
        (issue["code"], issue["message"]) for issue in decision.issues
    ))
    # A parked box is expected to have no candidate graph, so that issue is noise here.
    assert "bass_extension_snapshot_unstable" not in codes


def test_blocked_path_still_dedupes_topology_issues_when_parking_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jasper.active_speaker.graph.emit import parked as camilla_yaml_emit_parked

    real_emit = camilla_yaml_emit_parked.emit_active_speaker_parked_config

    def _too_narrow(*, output_count: int, topology_id: str) -> str:
        return real_emit(output_count=1, topology_id=topology_id)

    monkeypatch.setattr(
        camilla_yaml_emit_parked, "emit_active_speaker_parked_config", _too_narrow
    )

    broken = _topology_with_unmuted_tweeter()
    decision = safe_graph_for_current_topology(
        broken,
        statefile_path=tmp_path / "outputd-statefile.yml",
        parked_config_path=tmp_path / "active_speaker_parked.yml",
        **_write_authority(tmp_path),
    )

    assert decision.status == "blocked"
    codes = collections.Counter(issue["code"] for issue in decision.issues)
    assert codes["parked_graph_width_too_narrow"] == 1
    assert codes["tweeter_must_start_muted"] == 1
    assert not (tmp_path / "active_speaker_parked.yml").exists()


# A topology blocker cannot make the parked graph unsafe (#2145). Each other graph class
# still refuses it.


def test_blocker_bearing_roleful_draft_parks_instead_of_blocking(
    tmp_path: Path,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    draft = replace(
        topology,
        speaker_groups=tuple(
            replace(
                group,
                channels=tuple(
                    replace(channel, physical_output_index=None)
                    if channel.role == "tweeter"
                    else channel
                    for channel in group.channels
                ),
            )
            for group in topology.speaker_groups
        ),
    )
    contract = classify_output_contract(draft)
    assert contract.requires_roleful_graph is True
    assert [issue["code"] for issue in contract.issues] == [
        "physical_output_unassigned"
    ]

    _text, parked_graph = build_parked_muted_graph(draft)
    assert parked_graph.classification == GRAPH_PARKED_ALL_MUTED
    assert parked_graph.allowed is True

    decision = safe_graph_for_current_topology(
        draft,
        statefile_path=tmp_path / "outputd-statefile.yml",
        parked_config_path=tmp_path / "active_speaker_parked.yml",
        **_write_authority(tmp_path),
    )

    assert decision.status == PARKED_MUTED_STATUS
    assert decision.ok is True
    assert [issue["code"] for issue in decision.issues] == [
        "physical_output_unassigned"
    ]


def test_parked_exemption_is_scoped_to_the_parked_verdict(tmp_path: Path) -> None:
    broken = _topology_with_unmuted_tweeter()

    flat = classify_camilla_graph(topology=broken, text=_flat_yaml())
    assert flat.classification != GRAPH_PARKED_ALL_MUTED
    assert flat.allowed is False
    assert "tweeter_must_start_muted" in {
        issue["code"] for issue in flat.issues
    }

    active = classify_camilla_graph(
        topology=broken, text=_active_baseline_yaml("mono", 2)
    )
    assert active.classification != GRAPH_PARKED_ALL_MUTED
    assert active.allowed is False

    unknown = classify_camilla_graph(
        topology=broken, text="devices:\n  volume_limit: 0.0\n"
    )
    assert unknown.allowed is False


def test_parked_exemption_still_refuses_the_graphs_own_blockers(
    tmp_path: Path,
) -> None:
    """Only topology issues are exempt: a positive volume_limit still refuses the graph."""
    text, clean = build_parked_muted_graph(_active_topology("mono", "active_2_way"))
    assert clean.allowed is True
    assert text is not None

    tampered = text.replace("volume_limit: 0.0", "volume_limit: 6.0")
    assert tampered != text

    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=tampered
    )
    assert graph.allowed is False
    assert "volume_limit_positive" in {issue["code"] for issue in graph.issues}

    graph = classify_camilla_graph(
        topology=_topology_with_unmuted_tweeter(), text=tampered
    )
    assert graph.allowed is False
    assert "volume_limit_positive" in {issue["code"] for issue in graph.issues}


def test_parked_graph_claiming_the_marker_but_failing_its_proof_is_refused(
    tmp_path: Path,
) -> None:
    text, _clean = build_parked_muted_graph(_active_topology("mono", "active_2_way"))
    assert text is not None
    # Edited as text: a YAML round trip drops the source marker, which is a comment.
    tampered = text.replace(
        "\nmixers:",
        "\n  loud:\n"
        "    type: Gain\n"
        "    parameters: { gain: 240.0, inverted: false, mute: false }\n"
        "\nmixers:",
    ).rstrip("\n") + "\n  - type: Filter\n    channels: [0]\n    names: [loud]\n"
    assert "emit_active_speaker_parked_config" in tampered

    graph = classify_camilla_graph(
        topology=_topology_with_unmuted_tweeter(), text=tampered
    )

    assert graph.camilla_classification == CAMILLA_CLASS_ACTIVE_PARKED
    assert graph.classification == GRAPH_UNSAFE
    assert graph.allowed is False


def test_blocker_bearing_box_actually_writes_the_parked_statefile(
    tmp_path: Path,
    caplog,
) -> None:
    import logging

    draft = _topology_with_unmuted_tweeter()
    statefile = tmp_path / "outputd-statefile.yml"
    parked_path = tmp_path / "active_speaker_parked.yml"

    decision = safe_graph_for_current_topology(
        draft,
        statefile_path=statefile,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )
    assert decision.status == PARKED_MUTED_STATUS

    with caplog.at_level(logging.INFO):
        apply_safe_graph_decision_to_statefile(
            decision, statefile_path=statefile, topology=draft
        )

    assert parked_path.exists()
    assert read_camilla_statefile_config_path(statefile) == str(parked_path)
    # A literal, not PARKED_MUTED_STATUS: journal greps depend on this value.
    assert event_fields(caplog, "active_speaker.runtime_graph")["decision"] == "parked_muted"
    written = yaml.safe_load(parked_path.read_text(encoding="utf-8"))
    assert written["devices"]["playback"]["type"] == "File"


#: The expressions that a boundary call site may pass, as ``ast.unparse`` renders them. A
#: substring match on the method name would also accept an identity canonicalizer. A new
#: call site needs a human read before it goes in here.
_ALLOWED_CANONICALIZERS = frozenset({
    "lambda raw: controller.normalize_config_raw(raw, best_effort=False)",
    "lambda raw: cam.normalize_config_raw(raw, best_effort=False)",
})


def test_every_boundary_call_site_canonicalizes_through_camilladsp() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    call_sites: list[tuple[str, str]] = []
    for path in sorted((repo_root / "jasper").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(
                func, "id", None
            )
            if name != "classify_active_bass_extension_graph":
                continue
            supplied = {
                kw.arg: ast.unparse(kw.value)
                for kw in node.keywords
                if kw.arg is not None
            }
            assert "canonicalize_graph_text" in supplied, (
                f"{path.relative_to(repo_root)} calls the boundary without a "
                "canonicalizer"
            )
            call_sites.append(
                (str(path.relative_to(repo_root)), supplied["canonicalize_graph_text"])
            )

    assert call_sites, "boundary call sites should be discoverable"
    for where, expression in call_sites:
        assert expression in _ALLOWED_CANONICALIZERS, (
            f"{where} passes an unreviewed canonicalizer: {expression!r}. If it "
            "really does route through CamillaDSP's ReadConfig, add it to "
            "_ALLOWED_CANONICALIZERS; if it does not, the live-graph boundary "
            "will compare JTS-authored text against a default-filled readback "
            "and refuse everything (issue #2202)."
        )


# The boundary decides "running graph == selected file" from two of these digests and nothing
# else. A key that the digest ignores can hide a bypassed tweeter high-pass. Change one side
# only: a loss on both sides does not show.

_READBACK_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "camilla_readback"
    / "camilladsp_4.1.3_getconfig.yml"
)


def _graph_key_paths(node: object, prefix: tuple = ()) -> list[tuple]:
    found: list[tuple] = []
    if isinstance(node, dict):
        for key, value in node.items():
            found.append((*prefix, key))
            found.extend(_graph_key_paths(value, (*prefix, key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(_graph_key_paths(value, (*prefix, index)))
    return found


def _at(node: object, path: tuple) -> object:
    for step in path:
        node = node[step]  # type: ignore[index]
    return node


def _without(node: object, path: tuple) -> object:
    edited = copy.deepcopy(node)
    parent = _at(edited, path[:-1])
    del parent[path[-1]]  # type: ignore[union-attr]
    return edited


def _replacing(node: object, path: tuple, value: object) -> object:
    edited = copy.deepcopy(node)
    parent = _at(edited, path[:-1])
    parent[path[-1]] = value  # type: ignore[index]
    return edited


def _perturbed(value: object) -> object:
    if value is None:
        return False
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str):
        return value + "x"
    raise AssertionError(f"unexpected leaf type {type(value)!r}")


def test_graph_fingerprint_notices_every_dropped_key() -> None:
    text = _READBACK_FIXTURE.read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)
    baseline = _normalized_graph_fingerprint(text)
    # Without this, each assertion below could compare None with None.
    assert baseline is not None
    assert _normalized_graph_fingerprint(yaml.safe_dump(parsed, sort_keys=True)) == (
        baseline
    )

    paths = _graph_key_paths(parsed)
    assert len(paths) > 100, "the fixture should be a whole graph, not a stub"

    missed = [
        path
        for path in paths
        if _normalized_graph_fingerprint(
            yaml.safe_dump(_without(parsed, path), sort_keys=True)
        )
        == baseline
    ]
    assert missed == [], (
        "the graph digest ignores these keys, so a running graph that differs "
        f"only there would compare EQUAL to the selected file: {missed}"
    )


def test_graph_fingerprint_notices_every_changed_leaf() -> None:
    text = _READBACK_FIXTURE.read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)
    baseline = _normalized_graph_fingerprint(text)
    assert baseline is not None

    leaves = [
        path
        for path in _graph_key_paths(parsed)
        if not isinstance(_at(parsed, path), (dict, list))
    ]
    assert len(leaves) > 100, "the fixture should be a whole graph, not a stub"

    missed = [
        path
        for path in leaves
        if _normalized_graph_fingerprint(
            yaml.safe_dump(
                _replacing(parsed, path, _perturbed(_at(parsed, path))),
                sort_keys=True,
            )
        )
        == baseline
    ]
    assert missed == [], (
        "the graph digest ignores the VALUE at these paths, so a running graph "
        f"that differs only there would compare EQUAL: {missed}"
    )


@pytest.mark.parametrize(
    ("bypass_the_running_graph", "expected_allowed"),
    [(False, True), (True, False)],
    ids=["identical-graphs-allowed", "lone-bypassed-flag-refused"],
)
async def test_live_boundary_refuses_a_lone_bypassed_divergence(
    tmp_path: Path,
    bypass_the_running_graph: bool,
    expected_allowed: bool,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    text = _active_baseline_yaml("mono", 2)
    authority = _persisted_boundary(tmp_path, topology=topology, graph_text=text)

    running = yaml.safe_load(camilla_default_filled(text))
    assert running["pipeline"], "the emitted baseline should have a pipeline"
    if bypass_the_running_graph:
        running["pipeline"][0]["bypassed"] = True
    running_text = yaml.safe_dump(running, sort_keys=True)

    graph = await classify_active_bass_extension_graph(
        topology,
        statefile_path=authority["statefile_path"],
        read_active_graph_text=lambda: asyncio.sleep(0, result=running_text),
        canonicalize_graph_text=camilla_canonicalize,
        applied_baseline_path=authority["applied_baseline_path"],
    )

    assert graph.allowed is expected_allowed
    if not expected_allowed:
        assert "does not match" in graph.issues[0]["message"]


@pytest.mark.parametrize(
    ("already_loaded", "expected_status"),
    [(False, "select_active_baseline"), (True, "preserve_current")],
)
def test_applied_baseline_is_selected_without_channel_identity(
    tmp_path: Path, already_loaded: bool, expected_status: str,
) -> None:
    topology = _active_topology("mono", "active_2_way")
    assert all(
        "identity_verified" not in channel
        for group in topology.to_dict()["speaker_groups"]
        for channel in group["channels"]
    )
    baseline_path = tmp_path / "active_speaker_baseline.yml"
    baseline_path.write_text(_active_baseline_yaml("mono", 2), encoding="utf-8")

    decision = safe_graph_for_current_topology(
        topology,
        current_config_path=baseline_path if already_loaded else tmp_path / "missing.yml",
        **_write_authority(tmp_path, applied_config=baseline_path),
    )

    assert decision.status == expected_status
    assert decision.selected_config_path == str(baseline_path)
    assert decision.preferred_graph is not None
    assert decision.preferred_graph.allowed is True
    assert decision.preferred_graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME


def test_a_proved_statefile_is_stamped_with_the_topology_behind_it(
    tmp_path: Path,
) -> None:
    """The statefile half of jasper-camilla's startup gate."""

    topology = _active_topology("mono", "active_2_way")
    parked_path = tmp_path / "active_speaker_parked.yml"
    statefile = tmp_path / "outputd-statefile.yml"
    stamp = statefile_topology_stamp_path(statefile)
    assert stamp == statefile.with_name("outputd-statefile.yml.topology")

    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        parked_config_path=parked_path,
        **_write_authority(tmp_path),
    )
    assert apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=topology
    ) is True
    assert read_topology_fingerprint_stamp(stamp) == topology_fingerprint_stamp(
        topology
    )

    # A second apply that rewrites nothing still re-proves, so it re-stamps.
    stamp.unlink()
    assert apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=topology
    ) is False
    assert read_topology_fingerprint_stamp(stamp) == topology_fingerprint_stamp(
        topology
    )


def test_a_statefile_write_that_fails_leaves_the_old_proof_in_place(
    tmp_path: Path,
) -> None:
    """The stamp certifies a pointer that EXISTS, so it lands after the write."""

    first = _active_topology("mono", "active_2_way")
    moved = _active_topology("mono", "active_3_way")
    assert topology_fingerprint_stamp(moved) != topology_fingerprint_stamp(first)

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    statefile = state_dir / "outputd-statefile.yml"
    decision = safe_graph_for_current_topology(
        first,
        statefile_path=statefile,
        parked_config_path=tmp_path / "active_speaker_parked.yml",
        **_write_authority(tmp_path),
    )
    assert apply_safe_graph_decision_to_statefile(
        decision, statefile_path=statefile, topology=first
    ) is True

    # The next pass opens its stamp, then fails to write the pointer. The stamp directory
    # stays writable, so a writer that stamps first would succeed.
    stamp_statefile_convergence(statefile, moved, proved=False)
    elsewhere = replace(
        decision, selected_config_path=str(tmp_path / "some-other-graph.yml")
    )
    statefile.unlink()
    statefile.mkdir()

    with pytest.raises(OSError):
        apply_safe_graph_decision_to_statefile(
            elsewhere, statefile_path=statefile, topology=moved
        )

    assert read_topology_fingerprint_stamp(
        statefile_topology_stamp_path(statefile)
    ) == topology_fingerprint_stamp(first)
    assert read_topology_fingerprint_stamp(
        statefile_unproved_stamp_path(statefile)
    ) == topology_fingerprint_stamp(moved)


def test_an_apply_that_writes_no_statefile_stamps_nothing(tmp_path: Path) -> None:
    topology = _active_topology("mono", "active_2_way")
    statefile = tmp_path / "outputd-statefile.yml"
    decision = safe_graph_for_current_topology(
        topology,
        statefile_path=statefile,
        parked_config_path=tmp_path / "active_speaker_parked.yml",
        **_write_authority(tmp_path),
    )

    blocked = replace(decision, status="blocked", selected_config_path=None)
    assert blocked.ok is False

    assert apply_safe_graph_decision_to_statefile(
        blocked, statefile_path=statefile, topology=topology
    ) is False
    assert not statefile_topology_stamp_path(statefile).exists()


def test_parked_config_format_stays_pinned_regardless_of_playback_format():
    """The /dev/null File sink always has DEFAULT_PIPE_SINK_FORMAT."""
    from jasper.active_speaker.graph.emit.parked import emit_active_speaker_parked_config

    yaml = emit_active_speaker_parked_config(output_count=2)
    # The playback block only: the capture block always has S32_LE.
    playback_block = yaml.split("playback:", 1)[1]
    assert "type: File" in playback_block
    assert "format: S16_LE" in playback_block


def test_parked_config_format_stays_pinned_after_the_default_rebinds(
    monkeypatch,
):
    from jasper.active_speaker.graph.emit import parked as camilla_yaml_emit_parked

    monkeypatch.setattr("jasper.fanin.coupling.DEFAULT_PLAYBACK_FORMAT", "S32_LE")
    yaml = camilla_yaml_emit_parked.emit_active_speaker_parked_config(output_count=2)
    playback_block = yaml.split("playback:", 1)[1]
    assert "format: S16_LE" in playback_block  # DEFAULT_PIPE_SINK_FORMAT
