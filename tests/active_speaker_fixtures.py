# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared topology builders for active-speaker tests."""

from __future__ import annotations

import errno
import re
from pathlib import Path

import pytest

from jasper.active_speaker.camilla_yaml.emit_baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.camilla_yaml.decorate_dynamic_bass import _with_dynamic_bass
from jasper.active_speaker.candidate_bank import bank_candidate
from jasper.active_speaker.design_draft import DRIVER_RESEARCH_KIND, build_design_draft
from jasper.active_speaker.driver_safety import driver_research_targets
from jasper.active_speaker.output_contract import ACTIVE_BASELINE_SOURCE, ACTIVE_DRIVER_DOMAIN_SOURCE
from jasper.active_speaker.profile import required_driver_roles
from jasper.active_speaker.rear_seed import rear_seed
from jasper.audio_measurement.measurement_geometry import DeclaredGeometry
from jasper.audio_hardware import dac as dac_registry
from jasper.audio_hardware.dac import DacProfile
from jasper.dsp_control.camilla_config_contract import DRIVER_DOMAIN_PAIR_TRIM_FILTER
from jasper.audio_routes.camilla_emit import CHANNEL_SELECT_MIXER, emit_channel_select_mixer, emit_gain_filter
from jasper.dsp_control.dsp_apply import CamillaConfigValidationResult, ValidationStatus
from jasper.audio_routes.output_hardware import DUAL_APPLE_USB_C_DAC_4CH_DEVICE_ID
from jasper.audio_routes.output_topology import (
    OUTPUT_TOPOLOGY_KIND,
    OutputTopology,
)


#: A jts3-like cardioid cabinet: woofers 330 mm apart, the front panel 0.5 m from the wall.
REAR_SEED_DRAFT = {"manual_settings": {"rear_woofer_spacing_mm": 330.0}}
REAR_SEED_GEOMETRY = DeclaredGeometry(speaker_height_m=0.84, mic_height_m=0.84, distance_m=1.0,
                                      cabinet_back_wall_m=0.2, cabinet_depth_m=0.3, toe_in_degrees=0.0)


def rear_seed_document(**overrides) -> dict:
    """That cabinet's rear seed before any pair take, the document rear tests start from."""
    return {**rear_seed(48000, draft=REAR_SEED_DRAFT, geometry=REAR_SEED_GEOMETRY, views=()), **overrides}


def full_band_rear_document(bass: dict, cancellation: dict) -> dict:
    """A rear stage whose branches carry no filter, so their sum can peak over unity: each branch at
    0 dB, in phase and undelayed, with ``bass`` and ``cancellation`` set on top."""
    document = rear_seed_document(common_delay_ms=0.0)
    for name, fields in (("bass", bass), ("cancellation", cancellation)):
        document["rear"][name].update({"filters": [], "delay_ms": 0.0, "inverted": False, **fields})
    return document


def _topology(groups: list[dict], routing: dict | None = None, *,
              device_label: str = "HiFiBerry DAC8x") -> OutputTopology:
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "bench",
        "name": "Bench speaker",
        "status": "draft",
        "hardware": {
            "device_id": "hifiberry_dac8x",
            "device_label": device_label,
            "physical_output_count": 8,
            "card_id": "DAC8",
        },
        "speaker_groups": groups,
        "routing": routing or {},
    })


def _full_range_stereo() -> OutputTopology:
    return _topology(
        [
            {
                "id": "left",
                "label": "Left speaker",
                "kind": "left",
                "mode": "full_range_passive",
                "channels": [{"role": "full_range", "physical_output_index": 0}],
            },
            {
                "id": "right",
                "label": "Right speaker",
                "kind": "right",
                "mode": "full_range_passive",
                "channels": [{"role": "full_range", "physical_output_index": 1}],
            },
        ],
        {"main_left_group_id": "left", "main_right_group_id": "right"},
    )


def _full_range_mono() -> OutputTopology:
    return _topology(
        [
            {
                "id": "mono",
                "label": "Mono speaker",
                "kind": "mono",
                "mode": "full_range_passive",
                "channels": [{"role": "full_range", "physical_output_index": 0}],
            }
        ],
        {"mono_group_id": "mono"},
    )


def _active_group(kind: str, mode: str, start: int) -> dict:
    roles = ("woofer", "tweeter") if mode == "active_2_way" else (
        "woofer",
        "mid",
        "tweeter",
    )
    channels = []
    for offset, role in enumerate(roles):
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
        "mode": mode,
        "channels": channels,
    }


def _active_topology(layout: str, mode: str) -> OutputTopology:
    if layout == "mono":
        return _topology([_active_group("mono", mode, 0)], {"mono_group_id": "mono"})
    step = 2 if mode == "active_2_way" else 3
    return _topology(
        [_active_group("left", mode, 0), _active_group("right", mode, step)],
        {"main_left_group_id": "left", "main_right_group_id": "right"},
    )


def _subwoofer_topology(*, device_label: str = "HiFiBerry DAC8x") -> OutputTopology:
    return _topology(
        [
            {
                "id": "sub",
                "label": "Subwoofer",
                "kind": "subwoofer",
                "mode": "subwoofer",
                "channels": [{"role": "subwoofer", "physical_output_index": 0}],
            }
        ],
        {"subwoofer_group_ids": ["sub"]},
        device_label=device_label,
    )


def _dual_apple_stereo() -> OutputTopology:
    """Composite (dual-Apple) stereo: L on output 0, R on output 2."""
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "dual",
        "name": "Dual Apple",
        "status": "draft",
        "hardware": {
            "device_id": "dual_apple_usb_c_dac_4ch",
            "device_label": "Dual Apple",
            "physical_output_count": 4,
            "child_devices": [
                {"child_id": "a", "device_id": "apple_usb_c_dongle",
                 "device_label": "Apple A", "physical_output_indexes": [0, 1]},
                {"child_id": "b", "device_id": "apple_usb_c_dongle",
                 "device_label": "Apple B", "physical_output_indexes": [2, 3]},
            ],
        },
        "speaker_groups": [
            {"id": "left", "label": "Left", "kind": "left",
             "mode": "full_range_passive",
             "channels": [{"role": "full_range", "physical_output_index": 0}]},
            {"id": "right", "label": "Right", "kind": "right",
             "mode": "full_range_passive",
             "channels": [{"role": "full_range", "physical_output_index": 2}]},
        ],
        "routing": {"main_left_group_id": "left", "main_right_group_id": "right"},
    })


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
    return _with_dynamic_bass(text, preset, bass_extension)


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
    identity_verified: bool = True,
    tweeter_verified: bool | None = None,
    tweeter_output: int | None = None,
    topology_id: str = "bench_mono",
    topology_name: str = "Bench mono cabinet",
    group_label: str = "Mono cabinet",
    sub_label: str = "Subwoofer",
    device_id: str = "hifiberry_dac8x",
    device_label: str = "HiFiBerry DAC8x",
    physical_output_count: int = 8,
    card_id: str | None = "DAC8",
) -> OutputTopology:
    """Build the suite's guarded mono topology with evidence-backed variants."""

    resolved_tweeter_verified = (
        identity_verified if tweeter_verified is None else tweeter_verified
    )
    if mode == "active_2_way":
        channels = [
            {
                "role": "woofer",
                "physical_output_index": 0,
                "identity_verified": identity_verified,
            },
            {
                "role": "tweeter",
                "physical_output_index": 1
                if tweeter_output is None
                else tweeter_output,
                "identity_verified": resolved_tweeter_verified,
                "startup_muted": True,
                "protection_required": True,
            },
        ]
    elif mode == "active_3_way":
        channels = [
            {
                "role": "woofer",
                "physical_output_index": 0,
                "identity_verified": identity_verified,
            },
            {
                "role": "mid",
                "physical_output_index": 1,
                "identity_verified": identity_verified,
            },
            {
                "role": "tweeter",
                "physical_output_index": 2
                if tweeter_output is None
                else tweeter_output,
                "identity_verified": resolved_tweeter_verified,
                "startup_muted": True,
                "protection_required": True,
            },
        ]
    elif mode == "full_range_passive":
        channels = [
            {
                "role": "full_range",
                "physical_output_index": 0,
                "identity_verified": identity_verified,
            }
        ]
    else:
        raise ValueError(f"unsupported mono output topology mode: {mode}")

    speaker_groups = [
        {
            "id": "mono",
            "label": group_label,
            "kind": "mono",
            "mode": mode,
            "channels": channels,
        }
    ]
    routing: dict[str, object] = {"mono_group_id": "mono"}
    if with_subwoofer:
        speaker_groups.append(
            {
                "id": "sub",
                "label": sub_label,
                "kind": "subwoofer",
                "mode": "subwoofer",
                "channels": [
                    {
                        "role": "subwoofer",
                        "physical_output_index": 3 if mode == "active_3_way" else 2,
                        "identity_verified": True,
                        "startup_muted": True,
                    }
                ],
            }
        )
        routing["subwoofer_group_ids"] = ["sub"]

    hardware = {
        "device_id": device_id,
        "device_label": device_label,
        "physical_output_count": physical_output_count,
    }
    if card_id is not None:
        hardware["card_id"] = card_id

    topology = OutputTopology.from_mapping(
        {
            "artifact_schema_version": 1,
            "kind": OUTPUT_TOPOLOGY_KIND,
            "topology_id": topology_id,
            "name": topology_name,
            "status": "draft",
            "hardware": hardware,
            "speaker_groups": speaker_groups,
            "routing": routing,
        }
    )
    return topology


def passive_stereo_output_topology() -> OutputTopology:
    """Full-range passive left+right mains with no subwoofer.

    TWO physical outputs, so the roleful Layer-A graph a recommissioning round
    compiles fits the active ring's 2..8-channel accept-set.
    """
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "bench_stereo_passive",
        "name": "Bench stereo passive",
        "status": "draft",
        "hardware": {
            "device_id": "hifiberry_dac8x",
            "device_label": "HiFiBerry DAC8x",
            "physical_output_count": 8,
            "card_id": "DAC8",
        },
        "speaker_groups": [
            {
                "id": side, "label": side.title(), "kind": side,
                "mode": "full_range_passive",
                "channels": [{
                    "role": "full_range",
                    "physical_output_index": index,
                    "identity_verified": True,
                }],
            }
            for index, side in enumerate(("left", "right"))
        ],
        "routing": {"main_left_group_id": "left", "main_right_group_id": "right"},
    })


def dual_apple_output_topology() -> OutputTopology:
    """Build the suite's standard two-DAC active-speaker topology."""
    return mono_output_topology(
        topology_name="Bench mono",
        device_id=DUAL_APPLE_USB_C_DAC_4CH_DEVICE_ID,
        device_label="Dual Apple USB-C DACs",
        physical_output_count=4,
        card_id="",
    )


PASSIVE_ONLY_DAC_ID = "bench_passive_only_dac"
PASSIVE_ONLY_DAC_LABEL = "Bench passive-only DAC"


def register_passive_only_dac(monkeypatch) -> DacProfile:
    """Register a synthetic DAC that declares NO active outputd lane.

    The active-lane capability guard needs a subject, and as of the InnoMaker
    flip every profile in the shipped registry declares a lane — so pinning the
    guard against whichever real profile happens to lack one is what made these
    tests break each time a profile gained the lane. This synthetic stands in
    for the NEXT passive-only DAC the registry meets, which is the population
    the guard actually protects.

    Patches ``_BY_ID`` ONLY — the dict read at call time by both
    :func:`jasper.audio_hardware.dac.by_id` and
    :func:`~jasper.audio_hardware.dac.is_known_profile_id`, so every caller
    that resolves or tests a profile BY ID sees the synthetic one. Registry
    ENUMERATION is deliberately left alone: ``all_profiles()`` reads
    ``REGISTRY``, so it will NOT list it. That fits the guard surfaces under
    test, which all resolve ``topology.hardware.device_id`` through ``by_id``;
    a test that needs the synthetic profile enumerated has to patch
    ``REGISTRY`` as well.
    """

    profile = DacProfile(
        id=PASSIVE_ONLY_DAC_ID,
        label=PASSIVE_ONLY_DAC_LABEL,
        kind="single",
        physical_output_count=2,
        coherent_clock_domain=True,
        clock_domain_label="Single bench passive-only device clock",
        clock_domain_contract="single_device",
        outputd_sink="alsa",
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
            # (camilla_yaml.gates._assert_tweeter_crossover_honours_declared_floor)
            # will refuse it. That is not a bug in the gate; it is this fixture
            # declaring a floor it does not itself leave room under. The twin of
            # this block in tests/test_active_speaker_baseline_profile.py::_research
            # hit exactly that and now declares 2000; do the same here rather
            # than re-deriving the diagnosis, if you need downward room.
            # Left at 2500 because nothing currently CONSUMES this floor —
            # measured, not assumed: changing it to 2000 and running all 51
            # importers passes 2733 tests with nothing churning — so moving it
            # today would buy nothing. Change it freely when you need the room.
            "recommended_highpass_hz": 2500,
            "do_not_test_below_hz": 1200,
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
    from jasper.active_speaker.measured_crossover_candidate import (
        MeasuredCrossoverAlignment, MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError, driver_corrections,
    )
    from jasper.active_speaker.profile import ActiveSpeakerPreset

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
    from jasper.active_speaker.candidate_parts import candidate_from_applied_profile

    if (applied.get("source") or {}).get("measured_candidate_fingerprint"):
        return candidate_from_applied_profile(topology, applied)
    banked = bank_candidate(snapshot_candidate(applied["recomposition_snapshot"]))
    applied.setdefault("source", {})["measured_candidate_fingerprint"] = banked.fingerprint
    return banked.candidate


def applied_graph_fixture(topology, applied, *, playback_device=None):
    from jasper.active_speaker.branch_chain import confirmed_protection_sections
    from jasper.active_speaker.measurement_emit import MeasurementGraphProfile
    from jasper.active_speaker.profile import ActiveSpeakerPreset

    snapshot = applied["recomposition_snapshot"]
    preset = ActiveSpeakerPreset.from_mapping(snapshot["preset"])
    protection = snapshot.get("driver_protection")
    declaration = MeasurementGraphProfile(preset, topology, {}, playback_device or snapshot["playback_device"],
        confirmed_protection_sections(protection) if protection else empty_protection(preset))
    return declaration, bank_applied_fixture(applied, topology)


def compile_applied_fixture(topology, *, applied_profile, playback_device=None,
                            preference_filters=(), output_trim_db=0.0, drop_measured_correction=False,
                            bass_extension=None, room_peqs=None, out_path=None):
    from dataclasses import replace
    from jasper.active_speaker.measurement_emit import compile_tuning_graph

    declaration, candidate = applied_graph_fixture(topology, applied_profile, playback_device=playback_device)
    if drop_measured_correction:
        candidate = replace(candidate, linearization={}, blend_correction=())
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
    from jasper.active_speaker.playback_route import resolve_active_playback_device

    declaration, _candidate = applied_graph_fixture(topology, applied)
    draft = standard_design_draft(topology)
    def load(live_topology=None, *, playback_device=None, design_draft=None):
        return replace(declaration, playback_device=playback_device or (resolve_active_playback_device(topology)[0] if live_endpoint else declaration.playback_device))
    monkeypatch.setattr("jasper.active_speaker.measurement_emit.load_tuning_declaration", load)
    monkeypatch.setattr("jasper.active_speaker.design_draft.load_design_draft",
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
    from jasper.active_speaker.baseline_profile import baseline_candidate_fingerprint
    from jasper.active_speaker.baseline_record import prepare_applied_baseline_profile
    from jasper.active_speaker.state_paths import baseline_candidate_config_path
    from jasper.active_speaker.measurement_emit import compile_tuning_graph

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
    from jasper.active_speaker.candidate_parts import candidate_from_design_draft
    from jasper.active_speaker.measurement_emit import MeasurementGraphProfile
    from jasper.active_speaker.playback_route import resolve_active_playback_device

    candidate = candidate_from_design_draft(topology, draft)
    return MeasurementGraphProfile(candidate.source_preset, topology, {}, resolve_active_playback_device(topology)[0],
                                   empty_protection(candidate.source_preset)), candidate
