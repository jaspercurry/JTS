# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared topology builders for active-speaker tests."""

from __future__ import annotations

import errno
import json
import re
from pathlib import Path

import pytest
import yaml

from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.graph.emit.dynamic_bass import _dynamic_bass_graph
from jasper.active_speaker.graph.emit.document import _reserialize_keeping_header
from jasper.active_speaker.tune.bank import BankedCandidate, bank_candidate
from jasper.active_speaker.tune.candidate import (
    MeasuredCrossoverAlignment, MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError, driver_corrections,
)
from jasper.active_speaker.declaration.driver_safety import DRIVER_RESEARCH_KIND
from jasper.active_speaker.declaration.draft import build_design_draft
from jasper.active_speaker.declaration.driver_safety import driver_research_targets
from jasper.active_speaker.graph.output_contract import ACTIVE_BASELINE_SOURCE, ACTIVE_DRIVER_DOMAIN_SOURCE
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset, load_active_speaker_preset, required_driver_roles
from jasper.active_speaker.tune.rear_recipe import rear_recipe
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.output import dac as dac_registry
from jasper.cli import tune_document
from jasper.output.dac import DacProfile
from jasper.camilla.config_contract import DRIVER_DOMAIN_PAIR_TRIM_FILTER
from jasper.camilla.emit import CHANNEL_SELECT_MIXER, emit_channel_select_mixer, emit_gain_filter
from jasper.camilla.apply import CamillaConfigValidationResult, ValidationStatus
from jasper.output.topology import (
    OutputTopology,
)
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology


#: A bookshelf cardioid cabinet, its front panel 0.5 m from the wall.
REAR_RECIPE_GEOMETRY = DeclaredGeometry(speaker_height_m=0.84, mic_height_m=0.84, distance_m=1.0,
                                        cabinet_back_wall_m=0.2, cabinet_depth_m=0.3, cabinet_width_m=0.2,
                                        cabinet_height_m=0.35, toe_in_degrees=0.0)

#: A hand-held run's two poses as ``--poses`` states them: 1 m in front of the cabinet, then
#: 0.1 m behind its back panel (ADR-0498).
FRONT_AND_BEHIND_POSES = json.dumps([{"azimuth_deg": 0, "elevation_deg": 0},
                                     {"azimuth_deg": 0, "elevation_deg": 0, "kind": "behind", "distance_m": 0.1}])


def rear_recipe_document(**overrides) -> dict:
    """That cabinet's one-sided rear recipe, the document rear tests start from."""
    return {**rear_recipe(REAR_RECIPE_GEOMETRY, sides=1, sample_rate=48000), **overrides}


def epique_preset() -> ActiveSpeakerPreset:
    """A mono 2-way preset file: 2500 Hz corner, drivers of a real box."""
    return load_active_speaker_preset(
        Path(__file__).parent / "fixtures" / "epique_e150he44_eminence_f110m8_safe_v1.json")


def full_band_rear_document(bass: dict, cancellation: dict) -> dict:
    """A rear stage whose branches carry no filter, so their sum can peak over unity: each branch at
    0 dB, in phase and undelayed, with ``bass`` and ``cancellation`` set on top, and no direct all-pass."""
    document = rear_recipe_document(direct_allpass=[])
    for name, fields in (("bass", bass), ("cancellation", cancellation)):
        document["rear"][name].update({"filters": [], "delay_ms": 0.0, "inverted": False, **fields})
    return document


def _topology(groups: list[dict], routing: dict | None = None, *,
              device_label: str = "HiFiBerry DAC8x") -> OutputTopology:
    return saved_topology(
        *groups, routing=routing or {}, hardware=saved_hardware(card_id="DAC8", device_label=device_label))


def _full_range_stereo() -> OutputTopology:
    return saved_topology(saved_group("left"), saved_group("right", first=1), hardware=saved_hardware(card_id="DAC8"))


def _full_range_mono() -> OutputTopology:
    return saved_topology(saved_group("mono"), hardware=saved_hardware(card_id="DAC8"))


def _active_topology(layout: str, mode: str) -> OutputTopology:
    groups = [saved_group("mono", mode)]
    if layout != "mono":
        groups = [saved_group("left", mode), saved_group("right", mode, 2 if mode == "active_2_way" else 3)]
    return saved_topology(*groups, hardware=saved_hardware(card_id="DAC8"))


def _subwoofer_topology(*, device_label: str = "HiFiBerry DAC8x") -> OutputTopology:
    return saved_topology(
        saved_group("subwoofer"), hardware=saved_hardware(card_id="DAC8", device_label=device_label))


def driver_domain_graph(preset, *, playback_device, program_channel, pair_trim_db=0.0,
                        bass_extension=None, **kwargs):
    """Relocate a baseline for verifier tests, preserving its text-mutation seams."""
    text = emit_active_speaker_baseline_config(preset, playback_device=playback_device, **kwargs)
    text = text.replace(ACTIVE_BASELINE_SOURCE, ACTIVE_DRIVER_DOMAIN_SOURCE)
    text = re.sub(r"  active_baseline_headroom:\n(?:    [^\n]*\n)+", "", text)
    text = text.replace("active_baseline_headroom", DRIVER_DOMAIN_PAIR_TRIM_FILTER)
    text = text.replace("filters:\n", "filters:\n" + "\n".join(
        emit_gain_filter(DRIVER_DOMAIN_PAIR_TRIM_FILTER, -pair_trim_db)) + "\n", 1)
    text = text.replace("mixers:\n", "mixers:\n" + emit_channel_select_mixer(program_channel) + "\n", 1)
    text = text.replace("pipeline:\n", f"pipeline:\n  - type: Mixer\n    name: {CHANNEL_SELECT_MIXER}\n", 1)
    text = f"# program_channel={program_channel}\n# pair_trim_db={pair_trim_db:.3f}\n" + text
    if not bass_extension:
        return text
    return _reserialize_keeping_header(text, _dynamic_bass_graph(yaml.safe_load(text), preset, bass_extension))


def valid_camilla_config(path: str | Path) -> CamillaConfigValidationResult:
    """Return the suite's standard successful Camilla validation result."""
    return CamillaConfigValidationResult(
        status=ValidationStatus.VALID,
        path=str(path),
    )


def mono_output_topology(
    *,
    mode: str = "active_2_way",
    with_subwoofer: bool = False,
    tweeter_output: int | None = None,
    topology_name: str = "Bench mono cabinet",
    device_id: str = "hifiberry_dac8x",
    card_id: str | None = "DAC8",
) -> OutputTopology:
    """Build the suite's guarded mono topology with evidence-backed variants."""

    groups = [saved_group("mono", mode)]
    if tweeter_output is not None:
        groups[0]["channels"][-1]["physical_output_index"] = tweeter_output
    if with_subwoofer:
        groups.append(saved_group("subwoofer", first=3 if mode == "active_3_way" else 2))
    return saved_topology(
        *groups, topology_id="bench_mono", name=topology_name,
        hardware={**saved_hardware(card_id=card_id), "device_id": device_id},
    )


def passive_stereo_output_topology() -> OutputTopology:
    """Full-range passive left+right mains with no subwoofer."""
    return saved_topology(
        saved_group("left"), saved_group("right", first=1),
        hardware=saved_hardware(card_id="DAC8"),
        topology_id="bench_stereo_passive", name="Bench stereo passive",
    )


PASSIVE_ONLY_DAC_ID = "bench_passive_only_dac"
PASSIVE_ONLY_DAC_LABEL = "Bench passive-only DAC"


def register_passive_only_dac(monkeypatch) -> DacProfile:
    """Register a synthetic DAC that declares NO active outputd lane."""

    profile = DacProfile(
        id=PASSIVE_ONLY_DAC_ID,
        label=PASSIVE_ONLY_DAC_LABEL,
        physical_output_count=2,
        coherent_clock_domain=True,
        clock_domain_label="Single bench passive-only device clock",
        supported_card_matches=("bench passive only",),
        supports_active_outputd_lane=False,
    )
    monkeypatch.setattr(
        dac_registry,
        "_BY_ID",
        {**dac_registry._BY_ID, profile.id: profile},
    )
    return profile


def standard_driver_research(*, tweeter_gain_db: float = -18.5) -> dict:
    drivers = [
        {
            "role": "woofer",
            "model": "Epique E150HE-44",
            "recommended_lowpass_hz": 2500,
            "usable_frequency_range_hz": [45, 5000],
            "sources": ["https://example.test/woofer"],
        },
        {
            "role": "tweeter",
            "model": "F110M-8",
            # NOTE for the next author who writes an alternative-Fc test on this
            # fixture: 2500 here is ALSO the crossover_candidates frequency_hz
            # below, and since #2603 this one field IS the declared protection
            # floor. So this speaker has zero downward headroom -- any test that
            # nudges its crossover DOWN is proposing a crossover the driver's own
            # declaration forbids, and the apply-time gate
            # (graph.emit.gates._assert_tweeter_crossover_honours_declared_floor)
            # will refuse it. That is not a bug in the gate; it is this fixture
            # declaring a floor it does not itself leave room under. The twin of
            # this block in tests/active_speaker/tune/test_active_speaker_baseline_profile.py::_research
            # hit exactly that and now declares 2000; do the same here rather
            # than re-deriving the diagnosis, if you need downward room.
            # Left at 2500 because nothing currently CONSUMES this floor —
            # measured, not assumed: changing it to 2000 and running all 51
            # importers passes 2733 tests with nothing churning — so moving it
            # today would buy nothing. Change it freely when you need the room.
            "recommended_highpass_hz": 2500,
            "gain_offset_db": tweeter_gain_db,
            "sources": ["https://example.test/tweeter"],
        },
    ]
    return {
        "kind": DRIVER_RESEARCH_KIND,
        "drivers": drivers,
        "crossover_candidates": [
            {
                "between_roles": ["woofer", "tweeter"],
                "frequency_hz": 2500,
                "filter_type": "Linkwitz-Riley",
                "slope_db_per_octave": 24,
                "confidence": "medium",
            }
        ],
    }


def bind_role_rows(topology: OutputTopology, rows: list[dict]) -> list[dict]:
    """Each role's row once per researchable target of that role; a row no target takes fails loudly."""
    targets = driver_research_targets(topology)
    by_role = {row["role"]: row for row in rows}
    unplaced = set(by_role) - {target["role"] for target in targets}
    assert not unplaced, f"no researchable target for the {sorted(unplaced)} rows"
    return [{**by_role[target["role"]], "target_id": target["target_id"]} for target in targets]


def current_research(topology: OutputTopology, research: dict) -> tuple[dict, dict]:
    """``research``'s role rows answered for every researchable target, and the models that asks for."""
    drivers = bind_role_rows(topology, research["drivers"])
    return ({**research, "artifact_schema_version": 2, "drivers": drivers},
            {"target_models": {driver["target_id"]: driver["model"] for driver in drivers}})


def research_design_draft(topology: OutputTopology, research: dict | None, **kwargs) -> dict:
    if research is None:
        return build_design_draft(topology, **kwargs)
    reply, inputs = current_research(topology, research)
    return build_design_draft(topology, driver_research=reply,
                              operator_inputs={**kwargs.pop("operator_inputs", {}), **inputs}, **kwargs)


def standard_design_draft(topology: OutputTopology, *, tweeter_gain_db: float = -18.5) -> dict:
    return research_design_draft(topology, standard_driver_research(tweeter_gain_db=tweeter_gain_db),
                                 created_at="2026-06-14T12:00:00Z")


def empty_protection(preset) -> dict:
    """Every driver role confirmed with no protective section: a tuning graph adds
    no protection filter to what its candidate emits, and MEASURE divides out no
    emitted protection."""
    return {role: () for role in required_driver_roles(preset.way_count)}


def snapshot_candidate(snapshot):
    """The candidate an applied record's snapshot describes: its preset, trims, layers, and the
    alignment whose driver corrections equal the snapshot's."""
    from dataclasses import replace

    preset = ActiveSpeakerPreset.from_mapping(snapshot["preset"])
    corrections = snapshot["corrections"]
    candidate = MeasuredCrossoverCandidate(
        program_id="jts_saved_tune", analysis={"measurement_status": "unmeasured"}, source_preset=preset,
        role_attenuations_db={role: values["gain_db"] for role, values in corrections.items()},
        linearization={role: {"filters": list(filters)} for role, filters in snapshot.get("linearization", {}).items()},
        blend_correction=snapshot.get("blend_correction", ()), room_correction=snapshot.get("room_correction", {}),
        bass_extension=snapshot.get("bass_extension", {}), rear_calibration=snapshot.get("rear_calibration", {}),
    )
    for role, values in corrections.items():
        for polarity in ("keep", "invert"):
            if driver_corrections(candidate) == corrections:
                return candidate
            try:
                candidate = replace(candidate, alignment=MeasuredCrossoverAlignment(values["delay_ms"] * 1000, role, polarity))
            except MeasuredCrossoverCandidateError:
                continue
    assert driver_corrections(candidate) == corrections, "the snapshot's corrections have no candidate"
    return candidate


def bank_applied_fixture(applied, topology=None):
    """The candidate ``applied`` names; one that names none gets its snapshot's candidate banked
    and named on the record, as an apply does."""
    from jasper.active_speaker.tune.base import candidate_from_applied_profile

    if (applied.get("source") or {}).get("measured_candidate_fingerprint"):
        return candidate_from_applied_profile(topology, applied)
    banked = bank_candidate(snapshot_candidate(applied["recomposition_snapshot"]))
    applied.setdefault("source", {})["measured_candidate_fingerprint"] = banked.fingerprint
    return banked.candidate


def applied_graph_fixture(topology, applied, *, playback_device=None):
    from jasper.active_speaker.graph.branch_chain import confirmed_protection_sections
    from jasper.active_speaker.tune.compile import MeasurementGraphProfile
    from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset

    snapshot = applied["recomposition_snapshot"]
    preset = ActiveSpeakerPreset.from_mapping(snapshot["preset"])
    protection = snapshot.get("driver_protection")
    declaration = MeasurementGraphProfile(preset, topology, {}, playback_device or snapshot["playback_device"],
        confirmed_protection_sections(protection) if protection else empty_protection(preset))
    return declaration, bank_applied_fixture(applied, topology)


def compile_applied_fixture(topology, *, applied_profile, playback_device=None,
                            preference_filters=(), output_trim_db=0.0,
                            bass_extension=None, room_peqs=None, out_path=None):
    from dataclasses import replace
    from jasper.active_speaker.tune.compile import compile_tuning_graph

    declaration, candidate = applied_graph_fixture(topology, applied_profile, playback_device=playback_device)
    if bass_extension is not None:
        candidate = replace(candidate, bass_extension=bass_extension)
    if room_peqs is not None:
        assert not room_peqs
        candidate = replace(candidate, room_correction={})
    text = compile_tuning_graph(declaration, candidate=candidate,
        preference_filters=preference_filters, output_trim_db=output_trim_db)
    if out_path is not None:
        Path(out_path).write_text(text)
    return text, []


def declare_applied_fixture(monkeypatch, topology, applied, *, live_endpoint=False):
    from dataclasses import replace
    from jasper.active_speaker.graph.output_route import resolve_active_playback_device

    declaration, _candidate = applied_graph_fixture(topology, applied)
    draft = standard_design_draft(topology)
    def load(live_topology=None, *, playback_device=None, design_draft=None):
        return replace(declaration, playback_device=playback_device or (resolve_active_playback_device(topology)[0] if live_endpoint else declaration.playback_device))
    monkeypatch.setattr("jasper.active_speaker.tune.compile.load_tuning_declaration", load)
    monkeypatch.setattr("jasper.active_speaker.declaration.draft.load_design_draft",
                        lambda **kw: draft)


@pytest.fixture
def isolated_candidate_bank(tmp_path, monkeypatch):
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path / "sessions"))


def deny_reading(monkeypatch, *paths: Path) -> None:
    """Opening any of ``paths`` raises ``PermissionError``, as for a user the speaker's state is closed to."""
    open_path = Path.open

    def open_unless_denied(self: Path, *args, **kwargs):
        if self in paths:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return open_path(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_unless_denied)


def declared_profile_fixture(topology, *, design_draft, config_path, write=False):
    import hashlib
    from jasper.active_speaker.tune.applied import baseline_candidate_fingerprint
    from jasper.active_speaker.tune.applied_record import prepare_applied_baseline_profile
    from jasper.active_speaker.state_paths import baseline_candidate_config_path
    from jasper.active_speaker.tune.compile import compile_tuning_graph

    declaration, candidate = declared_graph_fixture(topology, design_draft)
    text = compile_tuning_graph(declaration, candidate=candidate)
    target = baseline_candidate_config_path(text, config_path)
    profile = prepare_applied_baseline_profile(
        bank_candidate(candidate), declaration=declaration, design_draft=design_draft,
        config_path=target, config_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )
    profile.update(status="ready_to_apply" if write else "ready_to_compile",
                   permissions={"may_compile": True}, issues=[])
    profile["candidate_fingerprint"] = baseline_candidate_fingerprint(profile)
    if write:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return profile


def declared_graph_fixture(topology, draft):
    from jasper.active_speaker.tune.base import candidate_from_design_draft
    from jasper.active_speaker.tune.compile import MeasurementGraphProfile
    from jasper.active_speaker.graph.output_route import resolve_active_playback_device

    candidate = candidate_from_design_draft(topology, draft)
    return MeasurementGraphProfile(candidate.source_preset, topology, {}, resolve_active_playback_device(topology)[0],
                                   empty_protection(candidate.source_preset)), candidate


def base_is(monkeypatch: pytest.MonkeyPatch, candidate) -> None:
    """``candidate`` is the base a tuning call that names none reads (ADR-0465): what ``schema`` and ``check`` build on."""
    monkeypatch.setattr(tune_document, "unnamed_base", lambda: (BankedCandidate(candidate, "", "", Path()), None))


def _two_way_preset(layout: str = "mono") -> dict:
    sides = ["mono"] if layout == "mono" else ["left", "right"]
    outputs = []
    index = 0
    for side in sides:
        for role in ("woofer", "tweeter"):
            outputs.append({
                "index": index,
                "side": side,
                "driver_role": role,
                "label": f"{side} {role}",
                "startup_muted": True,
            })
            index += 1
    return {
        "artifact_schema_version": 1,
        "kind": "jts_active_speaker_preset",
        "preset_id": "DE250-E150HE44-v1",
        "name": "DE250 + E150HE-44 test preset",
        "way_count": 2,
        "channel_map": {
            "layout": layout,
            "outputs": outputs,
        },
        "drivers": {
            "woofer": {
                "manufacturer": "Dayton Audio",
                "model": "Epique E150HE-44",
            },
            "tweeter": {
                "manufacturer": "B&C Speakers",
                "model": "DE250",
            },
        },
        "crossover_regions": [{
            "id": "woofer_tweeter",
            "lower_driver": "woofer",
            "upper_driver": "tweeter",
            "fc_hz": 1600,
            "target_type": "LinkwitzRiley",
            "order": 4,
            "lower_polarity": "non-inverted",
            "upper_polarity": "non-inverted",
            "delay_target_driver": "woofer",
            "delay_range_ms": [0.05, 0.30],
            "null_depth_threshold_db": 25,
        }],
        "safety": {
            "max_commissioning_level_db_spl": 85,
            "require_physical_tweeter_protection": True,
            "require_channel_identity_before_drivers": True,
            "emergency_stop_required": True,
        },
    }


def _three_way_preset(layout: str = "stereo") -> dict:
    sides = ["mono"] if layout == "mono" else ["left", "right"]
    outputs = []
    index = 0
    for side in sides:
        for role in ("woofer", "mid", "tweeter"):
            outputs.append({
                "index": index,
                "side": side,
                "driver_role": role,
                "label": f"{side} {role}",
                "startup_muted": True,
            })
            index += 1
    return {
        "artifact_schema_version": 1,
        "kind": "jts_active_speaker_preset",
        "preset_id": "test-3way-v1",
        "name": "Test 3-way preset",
        "way_count": 3,
        "channel_map": {"layout": layout, "outputs": outputs},
        "drivers": {
            "woofer": {"manufacturer": "Example", "model": "Woofer"},
            "mid": {"manufacturer": "Example", "model": "Midrange"},
            "tweeter": {"manufacturer": "Example", "model": "Tweeter"},
        },
        "crossover_regions": [
            {
                "id": "woofer_mid",
                "lower_driver": "woofer",
                "upper_driver": "mid",
                "fc_hz": 350,
                "target_type": "LinkwitzRiley",
                "order": 4,
                "lower_polarity": "non-inverted",
                "upper_polarity": "non-inverted",
                "delay_range_ms": [0.0, 0.5],
                "null_depth_threshold_db": 25,
            },
            {
                "id": "mid_tweeter",
                "lower_driver": "mid",
                "upper_driver": "tweeter",
                "fc_hz": 2500,
                "target_type": "LinkwitzRiley",
                "order": 4,
                "lower_polarity": "non-inverted",
                "upper_polarity": "non-inverted",
                "delay_range_ms": [0.0, 0.5],
                "null_depth_threshold_db": 25,
            },
        ],
        "safety": _two_way_preset()["safety"],
    }


def _rear_pair(layout):
    raw = _two_way_preset(layout)
    topology = _active_topology(layout, "active_2_way").to_dict()
    raw["artifact_schema_version"] = topology["artifact_schema_version"] = 2
    outputs = raw["channel_map"]["outputs"]
    # Synthetic wiring, preserving the original primary indices.
    for group in topology["speaker_groups"]:
        index = len(outputs)
        outputs.append({
            "index": index, "side": group["kind"], "driver_role": "woofer",
            "output_variant": "rear", "label": f"{group['kind']} rear", "startup_muted": True,
        })
        group["channels"].append({
            "role": "woofer", "output_variant": "rear", "physical_output_index": index,
            "startup_muted": True, "identity_verified": False,
        })
    return ActiveSpeakerPreset.from_mapping(raw), OutputTopology.from_mapping(topology)


def _one_sided_stereo_cardioid() -> tuple[ActiveSpeakerPreset, OutputTopology]:
    preset, topology = _rear_pair("stereo")
    raw, saved = preset.to_dict(), topology.to_dict()
    raw["channel_map"]["outputs"] = [output for output in raw["channel_map"]["outputs"]
                                     if (output["side"], output.get("output_variant")) != ("right", "rear")]
    for group in saved["speaker_groups"]:
        group["channels"] = [channel for channel in group["channels"]
                             if (group["id"], channel.get("output_variant")) != ("right", "rear")]
    return ActiveSpeakerPreset.from_mapping(raw), OutputTopology.from_mapping(saved)


def _rear_document(**overrides) -> dict:
    """The computed recipe, audible unless a case asks otherwise; its cancellation branch is delayed 1 ms
    unless the case sets ``rear``."""
    document = rear_recipe_document(**overrides)
    if "rear" not in overrides:
        document["rear"]["cancellation"]["delay_ms"] = 1.0
    return document


def _cardioid_baseline(document: dict | None = None, layout: str = "mono",
                       **kwargs) -> tuple[ActiveSpeakerPreset, OutputTopology, str]:
    preset, topology = _rear_pair(layout)
    return preset, topology, emit_active_speaker_baseline_config(
        preset, playback_device="jts_ring_active_playback", rear_calibration=document or _rear_document(), **kwargs,
    )


def _candidate(*, preset: ActiveSpeakerPreset | None = None, trims: dict[str, float] | None = None,
               program_id: str = "prog-abc123", **layers) -> MeasuredCrossoverCandidate:
    """A 2-way candidate with the given optional layers. A layer that is ``None`` stays out."""
    return MeasuredCrossoverCandidate(
        program_id=program_id,
        analysis={"drift_ppm": 12.5, "sweeps": ["w", "t", "w"]},
        source_preset=preset or ActiveSpeakerPreset.from_mapping(_two_way_preset()),
        role_attenuations_db={"woofer": 0.0, "tweeter": -3.5} if trims is None else trims,
        **{name: layer for name, layer in layers.items() if layer is not None},
    )


def _room_basis(**overrides: object) -> dict:
    return {
        "round_id": "round-7",
        "room_median_sha256": "a" * 64,
        "admitted_boosts_hz": [45.0],
        **overrides,
    }


def _room_correction(**overrides: object) -> dict:
    return {
        "sides": {"mono": [
            {"freq": 45.0, "q": 3.0, "gain": -4.0},
            {"freq": 120.0, "q": 2.0, "gain": -2.0},
        ]},
        "ceiling_hz": 300.0,
        "ceiling_source": "applied_candidate",
        "basis": _room_basis(),
        "boost_db_total": 0.0,
        "level_cost_db": 0.0,
        **overrides,
    }
