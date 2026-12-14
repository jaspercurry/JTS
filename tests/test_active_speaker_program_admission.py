# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Program admission checks driver caps, segment limits, and captured audio."""
from __future__ import annotations

import asyncio
import ast
from copy import deepcopy
import logging
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import numpy as np
import pytest

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")
import yaml
from scipy.io import wavfile

from jasper.active_speaker import commission_wiring, design_draft
from jasper.active_speaker.camilla_yaml.decorate_rear import _mute_unfitted_rear_outputs
from jasper.active_speaker.camilla_names import driver_baseline_gain_name
from jasper.active_speaker.commission_wiring import resolve_capture_preset
from jasper.active_speaker.crossover_v2 import conductor_context
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidate, effective_preset
from jasper.active_speaker.branch_chain import confirmed_protection_sections
from jasper.platform.speaker_layout import measurement_target_id
from jasper.active_speaker.crossover_v2.programs import (
    SessionExcitation, compose_summed_probe, excitation_from_context, probe_fader_db, program_for_spec,
)
from jasper.active_speaker.crossover_v2.measure_spec import CANDIDATE_SCOPES, MeasureSpec, branch_channels_for, branch_probes
from jasper.active_speaker.crossover_v2.composition import bind_program_composer
from jasper.active_speaker.crossover_v2.door import bind_measurement_graph
from jasper.active_speaker.crossover_v2.program_transaction import admission_incident
from jasper.active_speaker.capture_schedule import prepare_plan_captures
from jasper.active_speaker.angle_capture import request_for_preset
from jasper.active_speaker.movers import MOVER_HUMAN
from jasper.active_speaker.crossover_v2.priors import configured_crossover_transfers
from jasper.active_speaker.crossover_v2.summed_alignment import reference_from_graph
from jasper.active_speaker.driver_safety import compute_driver_safety_profile
from jasper.active_speaker.excitation_safety_plan import (
    ExcitationSafetyPlanError, ExcitationSafetyPlanRefusal, resolve_driver_excitation_ceilings,
)
from jasper.active_speaker.crossover_v2.refusal_copy import (
    REASON_DRIVER_SENSITIVITY_UNDECLARED, REASON_PROGRAM_OUTPUT_MUTED, REASON_REGISTRY, CrossoverV2Refused,
)
from jasper.active_speaker.preflight import PreflightIssue
from jasper.active_speaker.graph_transfer import complex_channel_transfer
from jasper.active_speaker.measurement import active_driver_targets
from jasper.active_speaker.measurement_emit import (
    MeasurementGraphProfile, compile_tuning_graph, emit_measurement_graph, measurement_graph_evidence,
    park_muted_outputs,
)
from jasper.active_speaker.measurement_level import scope_gains_db
from jasper.active_speaker.measurement_programs import (
    available_presets, offered_here, preset, programs_for_topology, run_preset,
)
from jasper.active_speaker.graph_safety import view_from_emitted_text
from jasper.active_speaker.program_headroom import charge_db, graph_headroom_db
from jasper.active_speaker.program_playback import ProgramPlaybackRefused
from jasper.active_speaker.profile import ActiveSpeakerPreset
from jasper.active_speaker.program_admission import (
    _gate_leak_refusals,
    ProgramAdmissionError,
    ProgramAdmissionRefusal,
    readmit_program_from_wav,
    readmit_summed_program_from_wav,
)
from jasper.active_speaker.graph.bass_extension import (
    classify_bass_extension_graph, desired_graph_approved, prove_desired_graph,
)
from jasper.bass_extension.dynamic import DynamicBassDescriptor, dynamic_bass_gain_reserve_db
from jasper.audio_routes.camilla_emit import emit_gain_filter, emit_linkwitz_riley
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.program import (
    KIND_SUMMED_SWEEP,
    KIND_SWEEP,
    RoleBand,
    _stimulus_id,
    build_measure_program,
    build_verify_program,
    is_level_probe,
    render_program_pcm,
    write_program_wav,
)
from tests._log_events import event_field_maps, event_fields, event_records
from tests.active_speaker_fixtures import (
    _active_topology, _full_range_stereo, empty_protection, full_band_rear_document, mono_output_topology,
    isolated_candidate_bank as isolated_candidate_bank, snapshot_candidate,
)
from tests.test_active_speaker_audition import ACTIVE_PCM, _applied_profile
from tests.test_crossover_v2_tuning_scope import BASS_EXTENSION, _trial_candidate
from tests.test_crossover_v2_session_graph import FakeCam, _entry, _graph as _session_graph
from tests.test_rear_output_foundation import _rear_document, _rear_pair
from tests.test_active_speaker_profile import _two_way_preset
from tests.crossover_v2_fixtures import SESSION_VOLUME_DB, _preset


def _profile_and_targets(
    *,
    rear: bool = False,
    passive: bool = False,
    layout: str = "mono",
    woofer_peak: float = 0.0,
    tweeter_peak: float = -65.0,
    max_sweep_duration_s: float = 6,
    woofer_floor: float = 500,
    woofer_measurement_floor: float | None = None,
    woofer_highpass: float | None = None,
    woofer_upper: float = 20_000,
    sensitivities: dict | None = None,
):
    """Asymmetric caps by default (woofer 0.0, tweeter -65): the realistic
    2-way shape whose ~65 dB spread is exactly what the (fixed) session-volume
    derivation must handle — symmetric fixtures masked the min/max inversion."""
    topology = (_rear_pair(layout)[1] if rear else mono_output_topology(
        mode="full_range_passive" if passive else "active_2_way",
    ) if layout == "mono" else _full_range_stereo() if passive else _active_topology(layout, "active_2_way"))

    def _limits(peak):
        return {
            "max_effective_peak_dbfs": peak,
            "max_sweep_duration_s": max_sweep_duration_s,
        }

    common = {
        "hard_excitation_band_hz": [500, 20_000],
        "measurement_band_hz": [500, 10_000],
    }
    drivers = [
            {
                **common,
                "hard_excitation_band_hz": [woofer_floor, woofer_upper],
                "measurement_band_hz": [
                    woofer_floor if woofer_measurement_floor is None else woofer_measurement_floor,
                    min(10_000, woofer_upper),
                ],
                "level_duration_limits": _limits(woofer_peak),
                "target_id": "mono:woofer",
                "role": "woofer",
                "model": "W",
                **({"recommended_highpass_hz": woofer_highpass} if woofer_highpass else {}),
                "cabinet": {
                    "enclosure_kind": "sealed",
                    "radiator_count": 1,
                    "baffle_width_mm": 210,
                },
            },
            {
                **common,
                "level_duration_limits": _limits(tweeter_peak),
                "target_id": "mono:tweeter",
                "role": "tweeter",
                "model": "T",
                # #2603: the tweeter's low limit is declared once, and its hard
                # band's floor and protective high-pass both derive from it.
                # This fixture used to share the woofer's 500 Hz hard floor
                # while declaring a 5000 Hz protective high-pass -- two numbers
                # for one driver's low limit, which is the shape the ruling
                # collapsed.
                "recommended_highpass_hz": 1500,
                "required_protection_filters": [
                    {"kind": "highpass", "cutoff_hz": 5000, "minimum_slope_db_per_octave": 24}
                ],
                "cabinet": {
                    "enclosure_kind": "sealed",
                    "radiator_count": 1,
                },
            },
    ]
    if passive:
        drivers = [{**drivers[0], "role": "full_range"}]
    # See ADR-0316: rear variants share limits but own a target id.
    by_role = {entry["role"]: entry for entry in drivers}
    drivers = [{**by_role[target["role"]], "target_id": target["target_id"],
                **({"sensitivity_db_2v83_1m": sensitivities[target["role"]]}
                   if target["role"] in (sensitivities or {}) else {})}
               for target in active_driver_targets(topology)]
    settings = {"drivers": drivers, "crossover_candidates": []}
    profile = compute_driver_safety_profile(
        topology,
        manual_settings=settings,
        driver_research=None,
    )
    targets = {measurement_target_id(t["role"], t.get("output_variant") or "primary"):
               t["target_fingerprint"] for t in active_driver_targets(topology)}
    return topology, profile, targets


def _roles(woofer_band=(500.0, 1600.0), tweeter_band=(1600.0, 10_000.0)):
    return [
        RoleBand("woofer", 0, FrequencyBand(*woofer_band)),
        RoleBand("tweeter", 1, FrequencyBand(*tweeter_band)),
    ]


@pytest.mark.parametrize("probe", [False, True], ids=["take", "its_probe"])
@pytest.mark.parametrize("scope", ["candidate", "timing"])
def test_way1_summed_full_band_is_admitted(tmp_path, scope, probe):
    """A summed take, and the level probe a close driverless one plays first
    (ADR-0403), pass summed admission through the same protected graph."""
    topology, safety, targets = _profile_and_targets(
        passive=True, woofer_floor=30, woofer_highpass=30, max_sweep_duration_s=4,
    )
    preset = resolve_capture_preset(topology)
    profile = MeasurementGraphProfile(
        preset, topology, {"full_range": 0}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = MeasuredCrossoverCandidate(
        program_id="way1", analysis={"source": "prescribed"}, source_preset=preset,
        role_attenuations_db={"full_range": 0.0},
    )
    excitation = SessionExcitation(
        (RoleBand("full_range", 0, FrequencyBand(20, 20000)),), {"full_range": 0},
        -20, None, {"full_range": 4}, (20, 20000),
    )
    program = (compose_summed_probe(excitation, MeasureSpec(kind="baseline", graph_scope="candidate",
                                                            candidate_id="way1", level_probe=True))
               if probe else excitation.verify_program(courtesy_prelude=True))
    wav = tmp_path / "way1.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=compile_tuning_graph(profile, candidate=candidate, scope=scope),
        topology=topology, safety_profile=safety, role_targets=targets, session_volume_db=-20,
        graph_evidence=measurement_graph_evidence(scope=scope, candidate=candidate),
    )
    assert admission.allowed
    assert admission.refusals == ()
    assert {segment.role for segment in admission.segments} == {"full_range"}
    assert is_level_probe(program) is probe
    assert {(s.f1_hz, s.f2_hz) for s in program.stimulus_segments() if s.kind == "summed_sweep"} == {(20, 20000)}


def _measure_program(session_volume_db, roles=None, gains=None, courtesy_prelude=False):
    roles = roles or _roles()
    # The default gain plan mirrors the corrected session-volume rule: the
    # woofer (highest cap) runs at the -6 dB digital guard; the tweeter
    # attenuates DOWN so gain + session_volume clears its -65 dB cap.
    gains = gains or {"woofer": -6.0, "tweeter": -46.0}
    return build_measure_program(
        gains, roles, downstream_gain_db=session_volume_db,
        courtesy_prelude=courtesy_prelude,
    )


def _admit(prog, *, topology, safety_profile, role_targets, session_volume_db, pcm=None):
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpdir:
        wav = Path(tmpdir) / "program.wav"
        if pcm is None:
            write_program_wav(wav, prog)
        else:
            clipped = np.clip(pcm, -1.0, 1.0)
            wavfile.write(
                str(wav), prog.sample_rate_hz, (clipped * 32767.0).astype(np.int16)
            )
        return readmit_program_from_wav(
            prog, wav, topology=topology, safety_profile=safety_profile,
            role_targets=role_targets, session_volume_db=session_volume_db,
        )


def test_clean_program_is_admitted():
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv)
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed
    assert all(s.execution_allowed for s in adm.segments)
    # N=3 interleaved (sweep-composition PR-A, #1668): sweep_w/t, _rep, _rep2.
    assert len(adm.segments) == 6
    facts = {c.channel: c for c in adm.channels}
    assert facts[0].peak_within_cap and facts[1].peak_within_cap
    assert facts[0].quiet_out_of_segment and facts[1].quiet_out_of_segment
    assert facts[0].peak_matches_manifest and facts[1].peak_matches_manifest


@pytest.mark.parametrize("low_hz", [10, 20, 30, 150, 500])
def test_driver_sweep_keeps_its_analysis_floor(low_hz):
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv, roles=_roles(woofer_band=(low_hz, 1600.0)))
    assert prog.segment("sweep_w").f1_hz == max(150, low_hz)
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed


def test_peak_over_ceiling_refuses():
    topology, profile, targets = _profile_and_targets()
    # A too-loud session volume pushes the tweeter's effective peak above its
    # -65 cap (gain -46 + volume -10 = -56 dBFS effective > -65).
    prog = _measure_program(-20.0)
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=-10.0,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS in adm.refusals
    assert ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP in adm.refusals


@pytest.mark.parametrize("segment_change, session_volume_db", [
    ({"gain_db": 1.0}, SESSION_VOLUME_DB),
    ({"f1_hz": 4000.0, "f2_hz": 2000.0}, SESSION_VOLUME_DB),
    ({}, 1.0),
])
def test_a_driver_segment_above_full_scale_never_reaches_the_cap_check(segment_change, session_volume_db):
    topology, profile, targets = _profile_and_targets()
    prog = _measure_program(SESSION_VOLUME_DB)
    pcm = render_program_pcm(prog)
    segments = tuple(
        replace(segment, **segment_change) if segment.segment_id == "sweep_w" else segment
        for segment in prog.segments
    )
    prog = replace(prog, segments=segments, stimulus_id=_stimulus_id(
        prog.phase, prog.sample_rate_hz, prog.channels, segments, prog.total_samples,
    ))
    with pytest.raises(ExcitationSafetyPlanError):
        _admit(
            prog, topology=topology, safety_profile=profile,
            role_targets=targets, session_volume_db=session_volume_db, pcm=pcm,
        )


@pytest.mark.parametrize("topology", [None, {}, "mono"])
def test_a_wrong_typed_topology_refuses_every_driver_segment(topology):
    _topology, profile, targets = _profile_and_targets()
    adm = _admit(
        _measure_program(SESSION_VOLUME_DB), topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=SESSION_VOLUME_DB,
    )
    assert ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS in adm.refusals
    assert not any(segment.execution_allowed for segment in adm.segments)


@pytest.mark.parametrize("malform", [lambda fp: f" {fp}", str.upper])
def test_a_malformed_role_target_fingerprint_never_reaches_admission(malform):
    topology, profile, targets = _profile_and_targets()
    with pytest.raises(ExcitationSafetyPlanError):
        _admit(
            _measure_program(SESSION_VOLUME_DB), topology=topology, safety_profile=profile,
            role_targets={**targets, "tweeter": malform(targets["tweeter"])},
            session_volume_db=SESSION_VOLUME_DB,
        )


def test_a_role_mapped_to_another_drivers_target_is_refused():
    topology, profile, targets = _profile_and_targets()
    adm = _admit(
        _measure_program(SESSION_VOLUME_DB), topology=topology, safety_profile=profile,
        role_targets={**targets, "tweeter": targets["woofer"]},
        session_volume_db=SESSION_VOLUME_DB,
    )
    assert ProgramAdmissionRefusal.TARGET_NOT_MAPPED in adm.refusals
    assert all(not segment.execution_allowed for segment in adm.segments if segment.role == "tweeter")


def test_asymmetric_caps_woofer_reaches_reference_while_tweeter_lands_at_cap():

    topology, profile, targets = _profile_and_targets(
        woofer_peak=0.0, tweeter_peak=-65.0
    )
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv, gains={"woofer": -6.0, "tweeter": -45.0})
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed
    by_id = {s.segment_id: s for s in adm.segments}
    # Woofer: effective ≈ V - guard = -26 dBFS, far above the old -70.
    assert by_id["sweep_w"].effective_peak_dbfs == pytest.approx(sv - 6.0)
    assert by_id["sweep_w"].execution_allowed
    # Tweeter: digitally attenuated to land exactly at its own -65 cap.
    assert by_id["sweep_t"].effective_peak_dbfs == pytest.approx(-65.0)
    assert by_id["sweep_t"].execution_allowed
    facts = {c.role: c for c in adm.channels}
    assert facts["woofer"].effective_true_peak_dbfs == pytest.approx(sv - 6.0, abs=0.1)
    assert facts["tweeter"].effective_true_peak_dbfs == pytest.approx(-65.0, abs=0.1)
    assert facts["woofer"].peak_within_cap and facts["tweeter"].peak_within_cap


def test_jts3_derived_ceiling_flows_through_production_composition_and_admission():
    """W6.5: the JTS3 shape (woofer cap -8, the tweeter declaring no level
    limit) with the DECLARED sensitivities (woofer 83.3 dB, tweeter 108.5 dB --
    25.2 dB delta).
    """
    from jasper.active_speaker.crossover_v2.programs import back_off_gain
    from jasper.audio_measurement.program import BASE_STIMULUS_PEAK_DBFS

    topology, profile, targets = _profile_and_targets(
        woofer_peak=-8.0, tweeter_peak=None, sensitivities={"woofer": 83.3, "tweeter": 108.5},
    )
    # The production context-site resolution (probe a: these ARE the caps
    # admission enforces below — one derivation, two consumers).
    caps = {}
    for role, fingerprint in targets.items():
        _band, cap = resolve_driver_excitation_ceilings(
            profile,
            fingerprint,
            program_admission=True,
        )
        caps[role] = float(cap)
    assert caps == {"woofer": -8.0, "tweeter": pytest.approx(-33.2)}
    sv = SESSION_VOLUME_DB
    # The production composition clamp (the same call SessionExcitation.measure_program
    # makes): nominal reference gain backed off against each resolved cap. The
    # tweeter's composed level is cap-DRIVEN: -33.2 - sv - 0.01 = -13.21 dB
    # digital -> -33.21 dBFS effective. Under the old -65 cap this program
    # would have been refused as CHANNEL_PEAK_OVER_CAP.
    gains = {
        role: back_off_gain(BASE_STIMULUS_PEAK_DBFS, sv, caps[role])
        for role in caps
    }
    prog = _measure_program(sv, gains=gains)
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed
    by_id = {s.segment_id: s for s in adm.segments}
    assert by_id["sweep_t"].effective_peak_dbfs == pytest.approx(-33.21)
    assert by_id["sweep_t"].execution_allowed
    facts = {c.role: c for c in adm.channels}
    assert facts["tweeter"].cap_dbfs == pytest.approx(-33.2)
    assert facts["tweeter"].effective_true_peak_dbfs == pytest.approx(-33.2, abs=0.1)
    assert facts["tweeter"].peak_within_cap
    # The woofer's own cap is untouched (low-frequency role): still -8.
    assert facts["woofer"].cap_dbfs == pytest.approx(-8.0)


def test_channel_manifest_peak_mismatch_refuses():
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv)
    pcm = render_program_pcm(prog)
    # Inflate the woofer channel's peak far above its declared -6 dBFS, but keep
    # it quiet enough (effective still <= cap) to isolate the manifest mismatch.
    pcm[prog.segment("sweep_w").start_sample, 0] = 0.9
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv, pcm=pcm,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.MANIFEST_PEAK_MISMATCH in adm.refusals


# --- courtesy-tone prelude (issue #1677) --------------------------------------
#
# test_readmit_courtesy_prelude_wav_is_admitted (below) already pins the
# false-positive-refusal fix -- a prelude-bearing program is allowed -- through
# the production door; these two cover paths it does not.


def test_courtesy_prelude_still_catches_energy_outside_both_stimulus_and_tone():
    """The fix narrows the mask to the tone's own window -- it must not
    accidentally silence the out-of-segment check altogether."""
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv, courtesy_prelude=True)
    pcm = render_program_pcm(prog)
    gap = prog.segment("courtesy_gap")
    pcm[gap.start_sample:gap.start_sample + 2000, 0] = 0.1
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv, pcm=pcm,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.OUT_OF_SEGMENT_ENERGY in adm.refusals


def test_courtesy_prelude_tampered_louder_than_cap_is_refused():
    """Defense in depth: the whole-file per-channel peak check reads the
    ACTUAL rendered bytes regardless of segment kind, so an (impossible via
    the real composer, but defensively tested) over-loud tone is still
    caught the same way a tampered stimulus would be."""
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv, courtesy_prelude=True)
    pcm = render_program_pcm(prog)
    tone1 = prog.segment("courtesy_tone_ch1")
    # Inflate the tweeter tone's own rendered samples to full scale -- far
    # above its admitted -65 dB cap even after the session-volume fold.
    pcm[tone1.start_sample:tone1.start_sample + tone1.n_samples, 1] = 0.99
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv, pcm=pcm,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP in adm.refusals
    assert ProgramAdmissionRefusal.MANIFEST_PEAK_MISMATCH in adm.refusals


def test_readmit_courtesy_prelude_wav_is_admitted(tmp_path):
    """Play-time re-admission (the ACTUAL seam ``play_program`` uses) also
    admits a prelude-bearing program cleanly from a fresh WAV byte readback."""
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv, courtesy_prelude=True)
    wav = tmp_path / "prog_prelude.wav"
    write_program_wav(wav, prog)
    adm = readmit_program_from_wav(
        prog, wav, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed, adm.refusals


def test_unmapped_role_refuses():
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv)
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets={"woofer": targets["woofer"]},  # tweeter missing
        session_volume_db=sv,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.TARGET_NOT_MAPPED in adm.refusals


def test_verify_program_not_admitted_here():
    topology, profile, targets = _profile_and_targets()
    prog = build_verify_program(1600.0)
    with pytest.raises(ProgramAdmissionError):
        _admit(
            prog, topology=topology, safety_profile=profile,
            role_targets=targets, session_volume_db=-65.0,
        )


# --- play-time re-admission from the rendered WAV bytes ----------------------


def test_readmit_clean_wav_is_admitted(tmp_path):
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv)
    wav = tmp_path / "prog.wav"
    write_program_wav(wav, prog)
    adm = readmit_program_from_wav(
        prog, wav, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed


def test_readmit_tampered_wav_is_refused(tmp_path):
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv)
    wav = tmp_path / "prog.wav"
    write_program_wav(wav, prog)
    rate, data = wavfile.read(str(wav))
    # Tamper: leak full-scale energy into the leading guard silence (ch0).
    data = data.copy()
    data[0:2000, 0] = 20000
    wavfile.write(str(wav), rate, data)
    adm = readmit_program_from_wav(
        prog, wav, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.OUT_OF_SEGMENT_ENERGY in adm.refusals


def test_readmit_wrong_shape_wav_is_refused(tmp_path):
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv)
    wav = tmp_path / "mono.wav"
    # A 1-channel WAV where the program expects 2 channels.
    wavfile.write(str(wav), prog.sample_rate_hz, np.zeros(prog.total_samples, dtype=np.int16))
    adm = readmit_program_from_wav(
        prog, wav, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.RENDER_SHAPE_MISMATCH in adm.refusals


def test_solved_gain_at_a_deep_driver_cap_is_admitted_in_the_effective_frame():
    """A solved MEASURE gain NUMERICALLY above a driver's cap is admissible."""
    from jasper.active_speaker.crossover_v2.programs import back_off_gain

    topology, profile, targets = _profile_and_targets(woofer_peak=-8.0)
    session_volume_db = -12.5
    # The solve tonight produced these; the composer clamps each against that
    # role's cap in the effective frame, exactly as
    # `SessionExcitation.measure_program` does.
    solved = {"woofer": -6.0, "tweeter": -24.656}
    caps = {"woofer": -8.0, "tweeter": -65.0}
    gains = {
        role: back_off_gain(solved[role], session_volume_db, caps[role])
        for role in solved
    }
    # The woofer's cap does NOT bind here: its ceiling in the digital frame is
    # -8.0 + 12.5 - 0.01, well above the solved -6.0, so the solve rides
    # through untouched. The tweeter's -65 cap DOES bind, and the composer —
    # not the solver — is what lowers it.
    assert gains["woofer"] == pytest.approx(-6.0)
    assert gains["tweeter"] < solved["tweeter"]

    prog = _measure_program(session_volume_db, gains=gains)
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=session_volume_db,
    )
    assert adm.allowed
    assert adm.refusals == ()
    by_id = {s.segment_id: s for s in adm.segments}
    assert by_id["sweep_w"].effective_peak_dbfs == pytest.approx(-18.5)
    facts = {c.role: c for c in adm.channels}
    assert facts["woofer"].cap_dbfs == pytest.approx(-8.0)
    assert facts["woofer"].peak_within_cap


def test_refused_program_publishes_binding_comparison(caplog):
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    prog = _measure_program(sv, gains={"woofer": -6.0, "tweeter": -40.0})
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS in adm.refusals
    code = "active_excitation_request_outside_level"
    for segment in adm.to_dict()["segments"]:
        assert segment["refusals"] == ([code] if segment["role"] == "tweeter" else [])
        assert segment["refusal_detail"] == (
            {code: {"requested": -60.0, "limit": -65.0}}
            if segment["role"] == "tweeter" else {}
        )
    fields, = event_field_maps(caplog, "active_speaker.program_admission")
    assert fields["result"] == "refused"
    assert fields["segment_refusals"] == code
    assert float(fields["session_volume_db"]) == sv


def test_declared_sweep_duration_equal_to_the_composed_length_refuses_every_measure():
    topology, profile, targets = _profile_and_targets(max_sweep_duration_s=4)
    sv = SESSION_VOLUME_DB
    # A woofer band whose phase-closing round lands ABOVE the 4 s request. The
    # rounding is a property of the band ratio, so which side of the limit a
    # given band falls on is incidental — the module default (500-1600) happens
    # to round DOWN to 3.9989 s and would pass. On jts3 the woofer's real
    # 150-4000 Hz band rounds UP to 4.0058 s.
    prog = _measure_program(sv, roles=_roles(woofer_band=(500.0, 2000.0)))
    adm = _admit(
        prog, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS in adm.refusals
    refused = {s.segment_id for s in adm.segments if s.refusals}
    # The woofer's 4.0 s sweep overshoots; the tweeter's 3.0 s one does not.
    assert "sweep_w" in refused
    assert "sweep_t" not in refused
    woofer = next(s for s in adm.segments if s.segment_id == "sweep_w")
    # Not a level breach: the refused segment is inside its cap.
    facts = {c.role: c for c in adm.channels}
    assert woofer.effective_peak_dbfs < facts["woofer"].cap_dbfs
    assert facts["woofer"].peak_within_cap
    assert prog.segment("sweep_w").n_samples / prog.sample_rate_hz > 4.0


@pytest.mark.parametrize(
    "change, refusal",
    [
        ("none", None),
        ("too_loud", ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP),
        ("too_long", ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS),
        ("declared_woofer_floor", None),
        ("missing_target", ProgramAdmissionRefusal.TARGET_NOT_MAPPED),
        ("missing_hp", ProgramAdmissionRefusal.GRAPH_NOT_PROVEN),
        ("boost_without_headroom", ProgramAdmissionRefusal.GRAPH_NOT_PROVEN),
        ("wav_length", ProgramAdmissionRefusal.RENDER_SHAPE_MISMATCH),
        ("outside_schedule", ProgramAdmissionRefusal.OUT_OF_SEGMENT_ENERGY),
    ],
)
def test_summed_admission_proves_the_whole_graph_and_actual_audio(tmp_path, change, refusal):
    from jasper.active_speaker.crossover_v2.programs import SessionExcitation
    from jasper.active_speaker.measurement_emit import MeasurementGraphProfile, compile_tuning_graph
    from jasper.active_speaker.profile import ActiveSpeakerPreset
    from tests.test_active_speaker_audition import ACTIVE_PCM, _applied_profile

    topology, profile, targets = _profile_and_targets(
        woofer_floor=500 if change == "declared_woofer_floor" else 100,
        max_sweep_duration_s=4,
    )
    applied = _applied_profile(topology)
    preset = ActiveSpeakerPreset.from_mapping(applied["recomposition_snapshot"]["preset"])
    graph_yaml = compile_tuning_graph(MeasurementGraphProfile(
        preset, topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM, empty_protection(preset),
    ), candidate=snapshot_candidate(applied["recomposition_snapshot"]))
    program = SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0.0, "tweeter": -65.0},
        session_volume_db=-20.0, fc_hz=2000, summed_sweep_band_hz=(20, 20000),
        sweep_duration_limits_s={} if change == "too_long" else {"woofer": 4, "tweeter": 4},
    ).verify_program(courtesy_prelude=True)
    if change == "missing_hp":
        graph_yaml = graph_yaml.replace(
            "type: LinkwitzRileyHighpass\n      freq: 1600.0000",
            "type: LinkwitzRileyHighpass\n      freq: 100.0000",
        )
    elif change == "boost_without_headroom":
        graph_yaml = graph_yaml.replace("gain: 2.0000", "gain: 12.0000")
    wav = tmp_path / "summed.wav"
    write_program_wav(wav, program)
    if change in ("too_loud", "wav_length", "outside_schedule"):
        rate, pcm = wavfile.read(wav)
        if change == "too_loud":
            pcm = (pcm.astype(np.int32) * 2).astype(np.int16)
        elif change == "wav_length":
            pcm = pcm[:-1]
        else:
            pcm[-24000:] = 1000
        wavfile.write(wav, rate, pcm)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph_yaml, topology=topology,
        safety_profile=profile,
        role_targets={"woofer": targets["woofer"]} if change == "missing_target" else targets,
        session_volume_db=-20.0,
    )
    if refusal is None:
        assert admission.allowed, admission.to_dict()
        assert {segment.role for segment in admission.segments} == {"woofer", "tweeter"}
        assert min(segment.band[0] for segment in admission.segments if segment.role == "tweeter") == 20
        assert admission.channels[0].cap_dbfs == -65
    else:
        assert not admission.allowed
        assert refusal in admission.refusals


@pytest.mark.parametrize("scope", ["candidate", "candidate_branches"])
@pytest.mark.parametrize("damage", [
    None, "missing", "wrong_output", "low_corner", "shallow_slope", "gain", "after_limiter",
    "upper_band", "lowpass_slope", "lowpass_missing", "lowpass_wrong_output",
])
def test_summed_scopes_preserve_declared_protection_before_admission(tmp_path, scope, damage):
    topology, safety, targets = _profile_and_targets(
        woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4,
        woofer_measurement_floor=60,
        woofer_upper=2000 if damage == "upper_band" else 4000,
    )
    assert not any(req["kind"] == "lowpass" for target in safety["targets"]
                   for req in target["required_protection_filters"])
    applied = _applied_profile(topology)
    preset = ActiveSpeakerPreset.from_mapping(applied["recomposition_snapshot"]["preset"])
    preset = replace(preset, crossover_regions=(replace(
        preset.crossover_regions[0], fc_hz=2500, order=2 if damage == "lowpass_slope" else 4,
    ),))
    applied["recomposition_snapshot"]["preset"] = preset.to_dict()
    saved = deepcopy(applied)
    measurement = MeasurementGraphProfile(
        preset, topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    text = compile_tuning_graph(
        measurement, scope=scope, candidate=_trial_candidate(measurement),
        branch_channels=measurement.role_channels if scope == "candidate_branches" else None,
    )
    graph = yaml.safe_load(text)
    highpasses = {
        name: value for name, value in graph["filters"].items()
        if value.get("parameters", {}).get("type") == "LinkwitzRileyHighpass"
    }
    assert {40, 2500} <= {value["parameters"]["freq"] for value in highpasses.values()}
    assert not any(name.startswith("bass_ext_") for name in graph["filters"])
    assert graph["devices"]["volume_limit"] == 0.0
    assert applied == saved
    name = next(name for name, value in highpasses.items() if value["parameters"]["freq"] == 40)
    step = next(step for step in graph["pipeline"] if name in step.get("names", []))
    assert step["channels"] == [0]
    limiter = next(value for value in step["names"] if graph["filters"][value]["type"] == "Limiter")
    assert step["names"].index(name) < step["names"].index(limiter)
    original_graph = deepcopy(graph)
    if damage in {"missing", "wrong_output", "after_limiter"}:
        step["names"].remove(name)
        if damage == "wrong_output":
            next(step for step in graph["pipeline"] if step.get("channels") == [1])["names"].append(name)
        elif damage == "after_limiter":
            step["names"].append(name)
    elif damage == "low_corner":
        graph["filters"][name]["parameters"]["freq"] = 30
    elif damage == "shallow_slope":
        graph["filters"][name]["parameters"]["order"] = 2
    elif damage == "gain":
        graph["filters"][name] = {"type": "Gain", "parameters": {"gain": 6}}
    elif damage in {"lowpass_missing", "lowpass_wrong_output"}:
        lowpass = next(name for name, value in graph["filters"].items()
                       if value.get("parameters", {}).get("type") == "LinkwitzRileyLowpass")
        step["names"].remove(lowpass)
        if damage == "lowpass_wrong_output":
            next(step for step in graph["pipeline"] if step.get("channels") == [1])["names"].append(lowpass)
    for original, changed in zip(original_graph["pipeline"], graph["pipeline"]):
        if "names" in original:
            text = text.replace(
                f"names: [{', '.join(original['names'])}]",
                f"names: [{', '.join(changed['names'])}]",
            )
    if damage in {"low_corner", "shallow_slope", "gain"}:
        replacement = (
            emit_gain_filter(name, 6) if damage == "gain" else emit_linkwitz_riley(
                name, highpass=True, freq_hz=30 if damage == "low_corner" else 40,
                order=2 if damage == "shallow_slope" else 4,
            )
        )
        text = text.replace(
            "\n".join(emit_linkwitz_riley(name, highpass=True, freq_hz=40, order=4)),
            "\n".join(replacement),
        )
    session_graph = _session_graph(
        FakeCam(entry_path=_entry(tmp_path)), tmp_path=tmp_path,
        emit_scoped=lambda *_: text,
    )
    session_graph.select_scope(
        scope, "trial" if scope in {"candidate", "candidate_branches"} else "",
        measurement.role_channels if scope == "candidate_branches" else None,
    )
    asyncio.run(session_graph.install())
    submitted = session_graph.installed_graph_yaml()
    submitted_graph = yaml.safe_load(submitted)
    submitted_graph.pop("description")
    assert submitted_graph == yaml.safe_load(text)
    program = SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0, "tweeter": -65},
        session_volume_db=-20, fc_hz=2500,
        sweep_duration_limits_s={"woofer": 4, "tweeter": 4},
        summed_sweep_band_hz=(20, 20000),
    ).verify_program(courtesy_prelude=True)
    if scope == "candidate_branches":
        from jasper.audio_measurement.branch_program import build_branch_program
        program = build_branch_program(program, measurement.role_channels)
    wav = tmp_path / "summed.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=submitted, topology=topology,
        safety_profile=safety, role_targets=targets, session_volume_db=-20,
    )
    assert admission.allowed is (damage in {None, "upper_band", "lowpass_slope"}), admission.to_dict()
    if not admission.allowed:
        assert ProgramAdmissionRefusal.GRAPH_NOT_PROVEN in admission.refusals


@pytest.mark.parametrize("damage", ["swapped_inputs", "loud_second_channel"])
def test_branch_admission_checks_both_input_routes_and_actual_channels(tmp_path, damage):
    from jasper.audio_measurement.branch_program import build_branch_program
    topology, safety, targets = _profile_and_targets(woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4)
    applied = _applied_profile(topology)
    preset = ActiveSpeakerPreset.from_mapping(applied["recomposition_snapshot"]["preset"])
    profile = MeasurementGraphProfile(preset, topology, {}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets))
    graph = compile_tuning_graph(profile, scope="candidate_branches", candidate=_trial_candidate(profile),
        branch_channels={"woofer": 1, "tweeter": 0} if damage == "swapped_inputs" else CROSSOVER_TAKE)
    program = build_branch_program(SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0, "tweeter": -65}, session_volume_db=-20,
        fc_hz=1600, sweep_duration_limits_s={"woofer": 4, "tweeter": 4},
    ).verify_program(courtesy_prelude=False), {"woofer": 0, "tweeter": 1})
    wav = tmp_path / "branches.wav"
    write_program_wav(wav, program)
    if damage == "loud_second_channel":
        rate, pcm = wavfile.read(wav)
        pcm[:, 1] *= 2
        wavfile.write(wav, rate, pcm)
    result = readmit_summed_program_from_wav(program, wav, graph_yaml=graph, topology=topology,
        safety_profile=safety, role_targets=targets, session_volume_db=-20)
    assert not result.allowed
    assert (ProgramAdmissionRefusal.GRAPH_NOT_PROVEN if damage == "swapped_inputs"
            else ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP) in result.refusals


@pytest.mark.parametrize("change", [None, "missing_descriptor", "processor", "woofer_peak"])
def test_dynamic_bass_admission_proves_graph_and_reserves_its_maximum_lift(tmp_path, change):
    topology, safety, targets = _profile_and_targets(
        woofer_floor=40, woofer_highpass=40, woofer_peak=-24,
        tweeter_peak=0, max_sweep_duration_s=4,
    )
    applied = _applied_profile(topology)
    applied["recomposition_snapshot"]["bass_extension"] = BASS_EXTENSION
    measurement = MeasurementGraphProfile(
        ActiveSpeakerPreset.from_mapping(applied["recomposition_snapshot"]["preset"]),
        topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    text = compile_tuning_graph(measurement, candidate=snapshot_candidate(applied["recomposition_snapshot"]))
    if change == "processor":
        text = text.replace("makeup_gain: 0.0", "makeup_gain: 3.0")
    program = build_verify_program(
        1600, gain_db=-6 if change == "woofer_peak" else -12,
        downstream_gain_db=-20, sweep_s=2,
    )
    wav = tmp_path / "bass.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=text, topology=topology,
        safety_profile=safety, role_targets=targets, session_volume_db=-20,
        graph_evidence=None if change == "missing_descriptor" else {"bass_extension": BASS_EXTENSION},
    )
    if change in {"missing_descriptor", "processor"}:
        assert admission.refusals == (ProgramAdmissionRefusal.GRAPH_NOT_PROVEN,)
    elif change == "woofer_peak":
        assert ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP in admission.refusals
        assert all(s.execution_allowed for s in admission.segments if s.role == "tweeter")
        assert any(not s.execution_allowed for s in admission.segments if s.role == "woofer")
    else:
        assert admission.allowed, admission.to_dict()
        assert admission.channels[0].cap_dbfs == pytest.approx(
            -24 - dynamic_bass_gain_reserve_db(DynamicBassDescriptor(**BASS_EXTENSION))
        )


@pytest.mark.parametrize("evidence_change", [None, "missing", "wrong_candidate"])
@pytest.mark.parametrize("scope", ["candidate", "candidate_branches", "timing"])
def test_summed_admission_proves_the_candidate_rear_stage(tmp_path, evidence_change, scope):
    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4,
    )
    channels = {"woofer": 0, "woofer:rear": 1} if scope == "candidate_branches" else {"woofer": 0, "tweeter": 1}
    profile = MeasurementGraphProfile(
        _rear_pair("mono")[0], topology, channels, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = replace(_trial_candidate(profile), bass_extension=BASS_EXTENSION,
                        rear_calibration=_rear_document())
    graph = compile_tuning_graph(profile, scope=scope, candidate=candidate,
                                 branch_channels=channels if scope == "candidate_branches" else None)
    evidence = measurement_graph_evidence(scope=scope, candidate=candidate)
    if evidence_change == "missing":
        evidence.pop("rear_calibration")
    elif evidence_change == "wrong_candidate":
        rear = evidence["rear_calibration"]
        evidence["rear_calibration"] = {**rear, "rear_muted": not rear["rear_muted"]}
    program = SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0, "tweeter": -65},
        session_volume_db=-20, fc_hz=1600,
        sweep_duration_limits_s={"woofer": 4, "tweeter": 4},
    ).verify_program(courtesy_prelude=True)
    if scope == "candidate_branches":
        program = _rear_take_program(channels)
    wav = tmp_path / "rear.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology, safety_profile=safety,
        role_targets=targets, session_volume_db=-20, graph_evidence=evidence,
    )
    if evidence_change:
        assert admission.refusals == (ProgramAdmissionRefusal.GRAPH_NOT_PROVEN,)
    else:
        assert admission.allowed, admission.to_dict()


@pytest.mark.parametrize("evidence_cleared,allowed", [(("room_correction", "bass_extension"), True), ((), False)])
def test_a_take_is_admitted_only_against_the_layers_it_plays(tmp_path, evidence_cleared, allowed):
    """A bass run's base plays its candidate with room and bass cleared; the
    admission proves that graph against evidence cleared the same way and
    refuses evidence still carrying the bass layer (ADR-0370)."""
    topology, safety, targets = _profile_and_targets(woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4)
    profile = MeasurementGraphProfile(
        _preset(), topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = replace(_trial_candidate(profile), bass_extension=BASS_EXTENSION)
    graph = compile_tuning_graph(profile, candidate=candidate, cleared_layers=("room_correction", "bass_extension"))
    program = SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0, "tweeter": -65},
        session_volume_db=-20, fc_hz=1600, sweep_duration_limits_s={"woofer": 4, "tweeter": 4},
    ).verify_program(courtesy_prelude=True)
    wav = tmp_path / "bass.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology, safety_profile=safety,
        role_targets=targets, session_volume_db=-20,
        graph_evidence=measurement_graph_evidence(scope="candidate", candidate=candidate, cleared_layers=evidence_cleared),
    )
    assert admission.allowed is allowed, admission.to_dict()


def test_cardioid_timing_admits_full_band_without_rear_lowpass(tmp_path, monkeypatch):
    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_floor=30, woofer_upper=4000,
        tweeter_peak=0, max_sweep_duration_s=4,
    )
    profile = MeasurementGraphProfile(
        _rear_pair("mono")[0], topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = replace(_trial_candidate(profile), rear_calibration=_rear_document())
    graph = compile_tuning_graph(profile, scope="timing", candidate=candidate)
    evidence = measurement_graph_evidence(scope="timing", candidate=candidate)
    proof = classify_bass_extension_graph(
        topology, evidence_source="desired", graph_text=graph,
        applied_baseline_state={"recomposition_snapshot": evidence},
    )
    assert proof.allowed
    # Runtime proof requires grouped crossover chains; isolate admission's band gate.
    monkeypatch.setattr("jasper.active_speaker.program_admission.prove_desired_graph",
                        lambda *args, **kwargs: proof)
    payload = yaml.safe_load(graph)
    rear = next(target for target in active_driver_targets(topology)
                if target["target_fingerprint"] == targets["woofer:rear"])
    for step in list(payload["pipeline"]):
        if rear["output_index"] not in step.get("channels", []):
            continue
        names = [name for name in step["names"]
                 if "Lowpass" not in payload["filters"][name].get("parameters", {}).get("type", "")]
        if names != step["names"]:
            step["channels"].remove(rear["output_index"])
            payload["pipeline"].insert(payload["pipeline"].index(step) + 1,
                                       {**step, "channels": [rear["output_index"]], "names": names})
    graph = yaml.safe_dump(payload)
    assert not any(
        "Lowpass" in payload["filters"][name].get("parameters", {}).get("type", "")
        for step in payload["pipeline"] if rear["output_index"] in step.get("channels", [])
        for name in step.get("names", [])
    )
    program = build_verify_program(
        1600, gain_db=-6, downstream_gain_db=-20, sweep_s=2,
        sweep_band_hz=(20, 20000),
    )
    wav = tmp_path / "timing.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology,
        safety_profile=safety, role_targets=targets, session_volume_db=-20,
        graph_evidence=evidence,
    )
    assert admission.allowed, admission.to_dict()
    assert {segment.role for segment in admission.segments} == {"woofer", "woofer:rear", "tweeter"}
    assert all(segment.band == (20, 20000) for segment in admission.segments
               if segment.segment_id == "sweep_verify")


def test_cardioid_timing_graph_plays_only_the_front_drivers_at_the_candidate_level():
    """#5632 F3: the summed timing take plays what its front-driver prediction models, never louder."""
    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_floor=30, woofer_upper=4000, tweeter_peak=0, max_sweep_duration_s=4,
    )
    profile = MeasurementGraphProfile(
        _rear_pair("mono")[0], topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = replace(_trial_candidate(profile), linearization={}, blend_correction=(),
                        rear_calibration=_rear_document())
    outputs = {measurement_target_id(target["role"], target.get("output_variant") or "primary"): target["output_index"]
               for target in active_driver_targets(topology)}
    hz = np.geomspace(20, 20000, 256)
    graphs = {scope: yaml.safe_load(compile_tuning_graph(profile, candidate, scope=scope)) for scope in ("timing", "candidate")}
    timing, household = (complex_channel_transfer(
        graphs[scope], hz, input_weights={0: 1.0, 1: 1.0}, output_channels=outputs,
        allow_limiter_passthrough=True, dynamic_bass_at_rest=True,
    ) for scope in ("timing", "candidate"))
    assert not np.any(timing["woofer:rear"]) and np.any(household["woofer:rear"])
    for target in ("woofer", "tweeter"):
        assert timing[target] == pytest.approx(household[target], rel=1e-4)
    # The same graphs through the prediction's own reader: only a live rear is a graph mismatch.
    configured, signs = configured_crossover_transfers(effective_preset(candidate))
    for scope, unmodelled in (("timing", ()), ("candidate", ("woofer:rear",))):
        reference = reference_from_graph(
            hz, np.zeros(hz.size), graphs[scope],
            output_channels={role: outputs[role] for role in ("woofer", "tweeter")},
            unmodelled_channels={"woofer:rear": outputs["woofer:rear"]},
            configured_response_by_role=configured, configured_polarity_by_role=signs, band_hz=(1200, 5000),
        )
        assert reference is not None and reference.unmodelled_targets == unmodelled


def test_a_front_boost_its_candidate_netted_makes_the_timing_take_quieter_never_louder():
    """ADR-0385: the take folds its candidate's whole charge into the trims, and its own graph charges
    the front-chain boost the candidate's woofer cut netted, so it plays quieter, never louder."""
    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_floor=30, woofer_upper=4000, tweeter_peak=0, max_sweep_duration_s=4)
    profile = MeasurementGraphProfile(_rear_pair("mono")[0], topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
                                      protection_sections_by_role=confirmed_protection_sections(safety, targets))
    front = {**_rear_document()["front"], "gain_db": -2.0, "filters": [
        {"type": "Biquad", "parameters": {"type": "Peaking", "freq": 60.0, "q": 1.0, "gain": 3.0}}]}
    candidate = replace(_trial_candidate(profile), blend_correction=(), rear_calibration=_rear_document(rear_muted=True, front=front),
                        linearization={"woofer": {"filters": [{"biquad_type": "Peaking", "freq": 60.0, "q": 1.0, "gain": -3.0}]}})
    graphs = [yaml.safe_load(compile_tuning_graph(profile, candidate, scope=scope)) for scope in ("timing", "candidate")]
    levels = [[graph["filters"][driver_baseline_gain_name(role)]["parameters"]["gain"]
               + graph["filters"]["active_baseline_headroom"]["parameters"]["gain"] for role in ("woofer", "tweeter")]
              for graph in graphs]
    assert [timing - household for timing, household in zip(*levels)] == [pytest.approx(-2.0, abs=1e-3)] * 2


def test_cardioid_composer_respects_the_rear_target_cap(tmp_path, monkeypatch):
    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_peak=-30, tweeter_peak=-30,
        woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4,
    )
    rear = next(target for target in safety["targets"]
                if target["target_fingerprint"] == targets["woofer:rear"])
    rear["level_duration_limits"]["max_effective_peak_dbfs"] = -36
    preset = _rear_pair("mono")[0]
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: {"driver_safety_profile": safety})
    monkeypatch.setattr(conductor_context, "ensure_crossover_preview_ready", lambda draft: None)
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", lambda topology: preset)
    context = conductor_context.resolve_conductor_context({
        "active": True, "targets": {"drivers": active_driver_targets(topology)},
    }, topology=topology)
    program = SessionExcitation(
        roles=context.roles_bands, caps_dbfs=context.driver_caps_dbfs,
        session_volume_db=probe_fader_db(context.driver_caps_dbfs), fc_hz=context.fc_hz,
        sweep_duration_limits_s=context.driver_sweep_duration_limits_s,
    ).verify_program(courtesy_prelude=True)
    assert context.driver_caps_dbfs == {"woofer": -30, "tweeter": -30, "woofer:rear": -36}
    assert max(segment.effective_peak_dbfs for segment in program.stimulus_segments()) <= -36
    profile = MeasurementGraphProfile(
        preset, topology, context.role_channels, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = replace(_trial_candidate(profile), rear_calibration=_rear_document())
    graph = compile_tuning_graph(profile, scope="candidate", candidate=candidate)
    wav = tmp_path / "rear-cap.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology, safety_profile=safety,
        role_targets=context.role_targets, session_volume_db=probe_fader_db(context.driver_caps_dbfs),
        graph_evidence=measurement_graph_evidence(scope="candidate", candidate=candidate),
    )
    assert admission.allowed, admission.to_dict()
    assert admission.channels[0].cap_dbfs == -36


def test_the_hf_derivation_anchors_on_each_low_frequency_role():
    """An output declaring no sensitivity takes its role's figure, and its own
    lower cap anchors."""
    _topology, safety, targets = _profile_and_targets(
        rear=True, woofer_peak=-30, tweeter_peak=None, woofer_floor=40, woofer_highpass=40,
        sensitivities={"woofer": 84.0, "tweeter": 109.2},
    )
    rear = next(target for target in safety["targets"] if target["target_fingerprint"] == targets["woofer:rear"])
    rear["level_duration_limits"]["max_effective_peak_dbfs"] = -36
    del rear["effective_sensitivity_db_2v83_1m"]
    _band, cap = resolve_driver_excitation_ceilings(safety, targets["tweeter"], program_admission=True)
    assert cap == pytest.approx(-61.2)


_TWEETERS = ("left:tweeter", "right:tweeter")
_WOOFERS = ("left:woofer", "left:woofer:rear", "right:woofer", "right:woofer:rear")


@pytest.mark.parametrize("figures, undeclared, disagreeing", [
    (dict.fromkeys(_TWEETERS), ["tweeter"], []),
    (dict.fromkeys(_WOOFERS), ["woofer"], []),
    (dict.fromkeys(_TWEETERS + _WOOFERS), ["tweeter", "woofer"], []),
    ({"left:woofer:rear": 85.0}, [], ["woofer"]),
    ({"right:tweeter": 100.8}, [], ["tweeter"]),
    ({**dict.fromkeys(_TWEETERS), "left:woofer:rear": 85.0}, ["tweeter"], ["woofer"]),
], ids=["tweeter-undeclared", "woofer-undeclared", "none-declared", "woofers-disagree", "tweeters-disagree",
        "tweeter-undeclared-woofers-disagree"])
def test_a_tweeter_that_cannot_derive_its_cap_refuses_naming_what_to_fix(figures, undeclared, disagreeing):
    """ADR-0382: declared or derived, else refused. The detail names the roles
    declaring no sensitivity apart from those whose outputs declare different
    ones. The naked-tone path keeps the class default."""
    _topology, safety, _targets = _profile_and_targets(
        rear=True, layout="stereo", woofer_peak=-30, tweeter_peak=None, woofer_floor=40, woofer_highpass=40,
        sensitivities={"woofer": 84.0, "tweeter": 109.2},
    )
    by_id = {target["target_id"]: target for target in safety["targets"]}
    for target_id, figure in figures.items():
        del by_id[target_id]["effective_sensitivity_db_2v83_1m"]
        if figure is not None:
            by_id[target_id]["effective_sensitivity_db_2v83_1m"] = figure
    tweeter = by_id["left:tweeter"]["target_fingerprint"]
    with pytest.raises(ExcitationSafetyPlanError) as refused:
        resolve_driver_excitation_ceilings(safety, tweeter, program_admission=True)
    assert (refused.value.code, refused.value.detail) == (
        ExcitationSafetyPlanRefusal.SENSITIVITY_UNDECLARED.value,
        {"undeclared_roles": undeclared, "disagreeing_roles": disagreeing},
    )
    assert resolve_driver_excitation_ceilings(safety, tweeter)[1] == pytest.approx(-65.0)


@pytest.mark.parametrize("shape, caps", [
    (dict(woofer_peak=None, tweeter_peak=None, sensitivities={"woofer": 84.0, "tweeter": 109.2}), {
        "woofer": {"cap_dbfs": 0.0, "cap_source": "class_default"},
        "tweeter": {"cap_dbfs": pytest.approx(-25.2), "cap_source": "sensitivity_delta:class_default"}}),
    (dict(woofer_peak=-8.0, tweeter_peak=-50.0), {
        "woofer": {"cap_dbfs": -8.0, "cap_source": "declared"},
        "tweeter": {"cap_dbfs": -50.0, "cap_source": "declared"}}),
    (dict(tweeter_peak=None), {
        "woofer": {"cap_dbfs": 0.0, "cap_source": "declared"},
        "tweeter": {"cap_dbfs": None, "cap_source": None, "reason": REASON_DRIVER_SENSITIVITY_UNDECLARED}}),
    (dict(passive=True, woofer_peak=None, woofer_floor=30, woofer_highpass=30), {
        "full_range": {"cap_dbfs": -65.0, "cap_source": "class_default"}}),
], ids=["derived", "declared", "refused", "full-range"])
def test_each_driver_publishes_its_cap_and_where_it_came_from(shape, caps):
    _topology, safety, targets = _profile_and_targets(**shape)
    assert conductor_context.published_driver_caps(safety, targets) == caps


def test_a_tweeter_without_a_declared_sensitivity_refuses_by_name_before_it_plays(monkeypatch):
    """The session door refuses before composing anything, naming the driver to
    declare, and the dry run and the web door both render its registry row."""
    topology, safety, _targets = _profile_and_targets(tweeter_peak=None, sensitivities={"woofer": 83.3})
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: {"driver_safety_profile": safety})
    monkeypatch.setattr(conductor_context, "ensure_crossover_preview_ready", lambda draft: None)
    with pytest.raises(CrossoverV2Refused) as refused:
        conductor_context.resolve_conductor_context(
            {"active": True, "targets": {"drivers": active_driver_targets(topology)}}, topology=topology)
    issue = PreflightIssue.from_code(refused.value.code, str(refused.value))
    assert (issue.code, issue.next_action["id"]) == (REASON_DRIVER_SENSITIVITY_UNDECLARED, "declare_driver_sensitivity")
    assert refused.value.__cause__.detail == {"undeclared_roles": ["tweeter"], "disagreeing_roles": []}


def _cardioid_solo_take(monkeypatch, target, *, rear_peak=None, stimulus_dbfs=0.0):
    """A one-driver take composed the production way: the real conductor
    context of a cardioid cabinet, its session excitation, the plan host.
    See ADR-0365."""
    from jasper.active_speaker.crossover_v2.journey import PHASE_LATERAL
    from jasper.web.correction_run_host import compose_plan_program

    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_peak=-30, tweeter_peak=-30, woofer_floor=20, woofer_upper=4000,
        max_sweep_duration_s=8)
    if rear_peak is not None:
        next(target for target in safety["targets"] if target["target_fingerprint"] == targets["woofer:rear"])[
            "level_duration_limits"]["max_effective_peak_dbfs"] = rear_peak
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: {"driver_safety_profile": safety})
    monkeypatch.setattr(conductor_context, "ensure_crossover_preview_ready", lambda draft: None)
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", lambda topology: _rear_pair("mono")[0])
    context = conductor_context.resolve_conductor_context({
        "active": True, "targets": {"drivers": active_driver_targets(topology)},
    }, topology=topology)
    spec = MeasureSpec(kind="baseline", branch_target_ids=(target,), stimulus=preset("nearfield/each").stimulus,
                       program_phase=PHASE_LATERAL, level_probe=True)
    excitation = replace(excitation_from_context(context), session_volume_db=probe_fader_db(context.driver_caps_dbfs))
    program = compose_plan_program(
        SimpleNamespace(excitation=excitation, gain_plan_db=None, set_program=lambda *args: None),
        spec, stimulus_dbfs)
    return topology, safety, context, spec, excitation, program


@pytest.mark.parametrize("target", ["woofer", "woofer:rear", "tweeter"])
def test_a_one_driver_take_is_composed_from_its_own_target_and_admitted(tmp_path, monkeypatch, target):
    """The PRODUCTION composer on a cardioid cabinet: a one-driver take plays
    its pilots and three bit-identical sweeps on its target alone, on channel
    0 of a program as wide as its graph's capture, inside the band and
    duration limit the conductor resolved for THAT target, and is admitted
    against that target's own declared caps, as is the pose's level probe."""
    from jasper.audio_measurement.excitation import NEAR_FIELD_SILENCE_S

    topology, safety, context, spec, _excitation, program = _cardioid_solo_take(monkeypatch, target)
    lo, hi = spec.stimulus["band_hz"]

    assert set(context.driver_bands) == set(context.driver_sweep_duration_limits_s) == set(context.role_targets)
    stimuli = program.stimulus_segments()
    assert program.channels == 2
    assert {(segment.role, segment.channel) for segment in stimuli} == {(target, 0)}
    assert stimuli[0].segment_id == f"pilot_{target}_lo"
    sweeps = [segment for segment in stimuli if segment.kind == "sweep"]
    assert len(sweeps) == 3
    assert len({(s.f1_hz, s.f2_hz, s.n_samples, s.gain_db) for s in sweeps}) == 1
    target_band = context.driver_bands[target]
    assert (sweeps[0].f1_hz, sweeps[0].f2_hz) == (max(target_band.lower_hz, lo), min(target_band.upper_hz, hi))
    assert sweeps[0].n_samples / program.sample_rate_hz <= context.driver_sweep_duration_limits_s[target]
    after_first_sound = program.segments[program.segments.index(stimuli[0]):]
    assert max(s.n_samples for s in after_first_sound if s.kind == "silence") <= round(
        NEAR_FIELD_SILENCE_S * program.sample_rate_hz)

    wav = tmp_path / "one_driver.wav"
    write_program_wav(wav, program)
    admission = readmit_program_from_wav(
        program, wav, topology=topology, safety_profile=safety, role_targets=context.role_targets,
        session_volume_db=probe_fader_db(context.driver_caps_dbfs))
    assert admission.allowed, admission.to_dict()
    *_, probe = _cardioid_solo_take(monkeypatch, target, stimulus_dbfs=None)
    write_program_wav(wav, probe)
    assert is_level_probe(probe)
    assert readmit_program_from_wav(
        probe, wav, topology=topology, safety_profile=safety, role_targets=context.role_targets,
        session_volume_db=probe_fader_db(context.driver_caps_dbfs)).allowed


@pytest.mark.parametrize("target", ["woofer", "woofer:rear"])
def test_a_branch_probe_sweeps_its_drivers_whole_band_and_is_admitted(tmp_path, monkeypatch, target):
    """The production composer on a cardioid cabinet: a front and rear branch
    take's probe of one branch sweeps that driver's whole band, from its floor,
    and is admitted against that driver's own caps (ADR-0403 §3)."""
    from jasper.active_speaker.crossover_v2.journey import PHASE_LATERAL
    from jasper.web.correction_run_host import compose_plan_program

    topology, safety, context, _spec, excitation, _take = _cardioid_solo_take(monkeypatch, target)
    take = MeasureSpec(kind="verify", graph_scope="candidate_branches", candidate_id="trial",
                       program_phase=PHASE_LATERAL, branch_target_ids=("woofer", "woofer:rear"), level_probe=True)
    probe_spec, = (spec for spec in branch_probes(take) if spec.branch_target_ids == (target,))
    probe = compose_plan_program(SimpleNamespace(excitation=excitation, gain_plan_db=None, set_program=lambda *args: None),
                                 probe_spec, None)
    band = context.driver_bands[target]

    assert is_level_probe(probe)
    assert {(segment.f1_hz, segment.f2_hz) for segment in probe.stimulus_segments()} == {(band.lower_hz, band.upper_hz)}
    wav = tmp_path / "branch_probe.wav"
    write_program_wav(wav, probe)
    assert readmit_program_from_wav(
        probe, wav, topology=topology, safety_profile=safety, role_targets=context.role_targets,
        session_volume_db=probe_fader_db(context.driver_caps_dbfs)).allowed


def test_a_rear_take_is_refused_when_only_the_rear_ceiling_is_lowered(tmp_path, monkeypatch):
    """Admission judges a one-driver take against the target it plays, never
    its role and never the composer's own numbers: lowering the rear woofer's
    declared ceiling alone, after composition, refuses the rear take."""
    topology, safety, context, _, _, program = _cardioid_solo_take(monkeypatch, "woofer:rear")
    wav = tmp_path / "rear.wav"
    write_program_wav(wav, program)
    peak = max(segment.effective_peak_dbfs for segment in program.stimulus_segments())
    next(target for target in safety["targets"] if target["target_fingerprint"] == context.role_targets["woofer:rear"])[
        "level_duration_limits"]["max_effective_peak_dbfs"] = peak - 6.0

    admission = readmit_program_from_wav(
        program, wav, topology=topology, safety_profile=safety, role_targets=context.role_targets,
        session_volume_db=probe_fader_db(context.driver_caps_dbfs))
    assert not admission.allowed


@pytest.mark.parametrize("low_hz", [10, 20, 40, 60])
@pytest.mark.parametrize("role, highpass", [("woofer", None), ("woofer", 40),
                                             ("tweeter", None), ("tweeter", 1500)])
def test_summed_room_band_uses_resolved_floor_without_adding_highpass(tmp_path, low_hz, highpass, role):
    topology, safety, targets = _profile_and_targets(
        woofer_floor=40, woofer_measurement_floor=60, max_sweep_duration_s=4,
        woofer_highpass=highpass if role == "woofer" else None,
    )
    if role == "tweeter" and highpass is None:
        next(target for target in safety["targets"] if target["role"] == role)["required_protection_filters"] = []
    applied = _applied_profile(topology)
    measurement = MeasurementGraphProfile(
        ActiveSpeakerPreset.from_mapping(applied["recomposition_snapshot"]["preset"]),
        topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    graph = compile_tuning_graph(measurement, candidate=snapshot_candidate(applied["recomposition_snapshot"]))
    program = SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0, "tweeter": -65},
        session_volume_db=-20, fc_hz=1600,
        sweep_duration_limits_s={"woofer": 4, "tweeter": 4},
        summed_sweep_band_hz=(low_hz, 20_000),
    ).verify_program(courtesy_prelude=True)
    wav = tmp_path / "room.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology,
        safety_profile=safety, role_targets=targets, session_volume_db=-20,
    )
    assert admission.allowed is (low_hz >= 20 and (role == "woofer" or highpass is not None)), admission.to_dict()
    sweep = next(segment for segment in admission.segments
                 if segment.role == role and segment.segment_id == "sweep_verify")
    assert sweep.refusals == (() if sweep.execution_allowed else (
        "program_segment_outside_limits", "active_excitation_request_outside_band"))


@pytest.mark.parametrize("failed", [(), ("low",), ("level",), ("duration",),
                                     ("low", "level", "duration")])
def test_summed_segment_refusal_codes_and_fields(tmp_path, caplog, failed):
    topology, safety, targets = _profile_and_targets(woofer_floor=40, max_sweep_duration_s=4)
    applied = _applied_profile(topology)
    preset = ActiveSpeakerPreset.from_mapping(applied["recomposition_snapshot"]["preset"])
    graph = compile_tuning_graph(MeasurementGraphProfile(
        preset, topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM, empty_protection(preset),
    ), candidate=snapshot_candidate(applied["recomposition_snapshot"]))
    program = build_verify_program(
        1600, gain_db=-6, downstream_gain_db=-20, sweep_s=2,
        sweep_band_hz=(20, 20000),
    )
    target = next(target for target in safety["targets"] if target["role"] == "tweeter")
    if "low" in failed:
        target["required_protection_filters"] = []
    target["level_duration_limits"]["max_effective_peak_dbfs"] = -30 if "level" in failed else 0
    target["level_duration_limits"]["max_sweep_duration_s"] = 1 if "duration" in failed else 4
    wav = tmp_path / "refusal.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology,
        safety_profile=safety, role_targets=targets, session_volume_db=-20,
    )
    sweep = next(segment for segment in admission.segments
                 if segment.role == "tweeter" and segment.segment_id == "sweep_verify")
    codes = {"low": "active_excitation_request_outside_band", "level": "active_excitation_request_outside_level", "duration": "active_excitation_request_outside_duration"}
    assert sweep.refusals == (("program_segment_outside_limits", *(codes[code] for code in failed))
                             if failed else ())
    records = event_records(caplog, "active_speaker.program_admission")
    assert len(records) == bool(failed)
    assert all(record.levelno == logging.WARNING for record in records)
    fields = event_field_maps(caplog, "active_speaker.program_admission")
    if failed:
        field = fields[0]
        assert field["result"] == "refused"
        assert field["stimulus_id"] == program.stimulus_id
        assert field["phase"] == program.phase
        assert field["refusals"].split(",") == [reason.value for reason in admission.refusals]
        assert float(field["session_volume_db"]) == -20
        assert field["segment_refusals"].split(",") == list(sweep.refusals)
    published = next(segment for segment in admission.to_dict()["segments"]
                     if segment["segment_id"] == sweep.segment_id and segment["role"] == sweep.role)
    expected = {
        "low": {"requested": [20, 20000], "limit": [1500, 20000]},
        "level": {"requested": -26.0, "limit": -30.0},
        "duration": {"requested": program.segment("sweep_verify").n_samples / 48000, "limit": 1.0},
    }
    assert published["refusal_detail"] == {codes[code]: expected[code] for code in failed}



CARDIOID_TAKE = {"woofer": 0, "woofer:rear": 1}
CROSSOVER_TAKE = {"woofer": 0, "tweeter": 1}


def _rear_take_inputs(branch_channels, *, layout="mono"):
    topology, safety, targets = _profile_and_targets(
        rear=True, layout=layout, woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4,
    )
    preset = _rear_pair(layout)[0]
    # ``role_channels`` is empty on purpose: a branch take's pair reaches the
    # emitter as the take's own argument, never from the box's acoustic roles.
    graph_profile = MeasurementGraphProfile(
        preset, topology, {}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    graph = compile_tuning_graph(
        graph_profile, scope="candidate_branches", candidate=_trial_candidate(graph_profile),
        branch_channels=branch_channels,
    )
    return topology, safety, targets, graph


def _rear_take_program(branch_channels):
    from jasper.audio_measurement.branch_program import build_branch_program

    return build_branch_program(SessionExcitation(
        roles=tuple(_roles()), caps_dbfs={"woofer": 0, "tweeter": -65}, session_volume_db=-20,
        fc_hz=1600, sweep_duration_limits_s={"woofer": 4, "tweeter": 4},
    ).verify_program(courtesy_prelude=False), branch_channels)


def _admit_rear_take(tmp_path, branch_channels, *, graph=None, layout="mono"):
    topology, safety, targets, emitted = _rear_take_inputs(branch_channels, layout=layout)
    program = _rear_take_program(branch_channels)
    wav = tmp_path / "branches.wav"
    write_program_wav(wav, program)
    return targets, program, readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph or emitted, topology=topology, safety_profile=safety,
        role_targets=targets, session_volume_db=-20,
    )


def test_rear_declared_topology_is_admitted_with_the_rear_parked(tmp_path):
    """A rear woofer is a THIRD physical target of a two-way speaker, so the
    admission map is 1:1 over targets and the crossover take is no longer
    refused as unmapped."""
    targets, program, admission = _admit_rear_take(tmp_path, CROSSOVER_TAKE)
    assert set(targets) == {"woofer", "tweeter", "woofer:rear"}
    assert admission.allowed, admission.to_dict()
    assert {segment.role for segment in admission.segments} == set(CROSSOVER_TAKE)
    # One clock, one level: solo, solo, repeat, repeat, then the summed verify.
    assert program.channels == 2
    sweeps = [s for s in program.segments if s.kind in (KIND_SWEEP, KIND_SUMMED_SWEEP)]
    assert len({s.gain_db for s in sweeps}) == 1
    assert [(s.segment_id, s.role, s.channel) for s in sweeps] == [
        ("sweep_w", "woofer", 0), ("sweep_t", "tweeter", 1),
        ("sweep_w_rep", "woofer", 0), ("sweep_t_rep", "tweeter", 1),
        ("sweep_verify", None, 0), ("sum_companion", None, 1),
    ]


def test_a_graph_that_feeds_a_parked_target_is_refused(tmp_path):
    """The other half of the routing contract: a parked dest must carry no
    source, so a graph cannot quietly excite a driver the take parked."""
    graph = yaml.safe_load(_rear_take_inputs(CARDIOID_TAKE)[3])
    parked, = [entry for entry in graph["mixers"]["split_active_2way"]["mapping"] if entry["dest"] == 1]
    parked["sources"] = [{"channel": 0, "gain": 0, "inverted": False}]
    _targets, _program, admission = _admit_rear_take(tmp_path, CARDIOID_TAKE, graph=yaml.safe_dump(graph))
    assert ProgramAdmissionRefusal.GRAPH_NOT_PROVEN in admission.refusals


def _two_sided_take(shape, *, branches=False, layout="stereo"):
    """A whole-speaker take, by default on a speaker with two sides. ``role_targets``
    names one output of each role, as the session's map does."""
    from jasper.audio_measurement.branch_program import build_branch_program

    topology, safety, targets = _profile_and_targets(
        rear=shape == "cardioid", passive=shape == "passive", layout=layout,
        woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4,
    )
    preset = (_rear_pair(layout)[0] if shape == "cardioid" else resolve_capture_preset(topology)
              if shape == "passive" else ActiveSpeakerPreset.from_mapping(_two_way_preset(layout)))
    roles = {"full_range": 0} if shape == "passive" else CROSSOVER_TAKE
    profile = MeasurementGraphProfile(preset, topology, {} if branches else roles, ACTIVE_PCM,
                                      protection_sections_by_role=confirmed_protection_sections(safety, targets))
    candidate = (MeasuredCrossoverCandidate(program_id="way1", analysis={"source": "prescribed"},
                                            source_preset=preset, role_attenuations_db={"full_range": 0.0})
                 if shape == "passive" else _trial_candidate(profile))
    graph = compile_tuning_graph(profile, scope="candidate_branches" if branches else "candidate",
                                 candidate=candidate, branch_channels=roles if branches else None)
    bands = (RoleBand("full_range", 0, FrequencyBand(20, 20000)),) if shape == "passive" else tuple(_roles())
    excitation = SessionExcitation(
        roles=bands, caps_dbfs={"full_range": 0} if shape == "passive" else {"woofer": 0, "tweeter": -65},
        session_volume_db=-20, fc_hz=None if shape == "passive" else 1600,
        sweep_duration_limits_s=dict.fromkeys(roles, 4), summed_sweep_band_hz=(20, 20000),
    )
    program = (build_branch_program(excitation.verify_program(courtesy_prelude=False), roles) if branches
               else excitation.verify_program(courtesy_prelude=True))
    return topology, safety, targets, graph if branches else park_muted_outputs(graph), program


def _admit_summed(tmp_path, topology, safety, targets, graph, program):
    wav = tmp_path / "take.wav"
    write_program_wav(wav, program)
    return readmit_summed_program_from_wav(program, wav, graph_yaml=graph, topology=topology,
                                           safety_profile=safety, role_targets=targets, session_volume_db=-20)


def _with_pipeline(graph, change):
    payload = yaml.safe_load(graph)
    change(payload)
    header = "\n".join(line for line in graph.splitlines() if line.startswith("#"))
    return header + "\n" + yaml.safe_dump(payload, sort_keys=False)


@pytest.mark.parametrize("shape, branches", [
    ("active", False), ("active", True), ("passive", False), ("cardioid", False), ("cardioid", True),
])
def test_a_two_sided_speaker_is_admitted_output_by_output(tmp_path, shape, branches):
    """A map naming one output of each role admits a take on both sides, and the
    record names every output it judged (ADR-0478)."""
    take = _two_sided_take(shape, branches=branches)
    admission = _admit_summed(tmp_path, *take)
    assert admission.allowed, admission.to_dict()
    fronts = {t["target_id"] for t in active_driver_targets(take[0]) if t.get("output_variant", "primary") == "primary"}
    assert len(fronts) == (2 if shape == "passive" else 4)
    assert {segment.role for segment in admission.segments} == fronts
    left, right = ({(s.role.partition(":")[2], s.segment_id) for s in admission.segments if s.role.startswith(side)}
                   for side in ("left:", "right:"))
    assert left == right


_OWN_NUMBERS = {
    "band": lambda target: target.update(hard_excitation_band_hz=[2000.0, 20000.0]),
    "cap": lambda target: target["level_duration_limits"].update(max_effective_peak_dbfs=-70.0),
    "sweep": lambda target: target["level_duration_limits"].update(max_sweep_duration_s=2.0),
    "filter": lambda target: target["required_protection_filters"][0].update(cutoff_hz=2000.0),
}


def _drop_own_highpass(output):
    def change(payload):
        step = next(step for step in payload["pipeline"] if output in step.get("channels", ())
                    and any(name.endswith("_hp") for name in step["names"]))
        step["channels"] = [channel for channel in step["channels"] if channel != output]
        payload["pipeline"].append({"type": "Filter", "channels": [output],
                                    "names": [name for name in step["names"] if not name.endswith("_hp")]})
    return change


def _feed_from_woofer_channel(output):
    def change(payload):
        entry, = [entry for name, mixer in payload["mixers"].items() if name.startswith("split_active_")
                  for entry in mixer["mapping"] if entry["dest"] == output]
        entry["sources"][0]["channel"] = CROSSOVER_TAKE["woofer"]
    return change


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("fault, code", [
    ("band", ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS),
    ("cap", ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS),
    ("sweep", ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS),
    ("filter", ProgramAdmissionRefusal.GRAPH_NOT_PROVEN),
    ("chain", ProgramAdmissionRefusal.GRAPH_NOT_PROVEN),
    ("chain_past_the_door", ProgramAdmissionRefusal.GRAPH_NOT_PROVEN),
    ("routing", ProgramAdmissionRefusal.GRAPH_NOT_PROVEN),
])
def test_one_output_outside_its_own_numbers_refuses_the_take(tmp_path, monkeypatch, side, fault, code):
    """Each output is judged on its own driver data and its own place in the graph:
    the map names the right side, and either side failing refuses the take. The graph
    door refuses a chain that differs by side first; past it, the admission still does."""
    if fault == "chain_past_the_door":
        monkeypatch.setattr("jasper.active_speaker.program_admission.desired_graph_approved", lambda _graph: True)
    topology, safety, targets, graph, program = _two_sided_take("active", branches=fault == "routing")
    tweeter, = [t for t in active_driver_targets(topology) if t["target_id"] == f"{side}:tweeter"]
    assert (targets["tweeter"] == tweeter["target_fingerprint"]) is (side == "right")
    if fault in _OWN_NUMBERS:
        _OWN_NUMBERS[fault](next(t for t in safety["targets"]
                                 if t["target_fingerprint"] == tweeter["target_fingerprint"]))
    else:
        change = _feed_from_woofer_channel if fault == "routing" else _drop_own_highpass
        graph = _with_pipeline(graph, change(tweeter["output_index"]))
    admission = _admit_summed(tmp_path, topology, safety, targets, graph, program)
    assert not admission.allowed
    assert code in admission.refusals


_MAPS = {
    "missing_role": lambda t: {"woofer": t["woofer"]},
    "stray_fingerprint": lambda t: {**t, "tweeter": "0" * 64},
    "stray_entry": lambda t: {**t, "extra": "0" * 64},
    "misnamed_entry_first": lambda t: {"x": t["woofer"], **t},
    "misnamed_entry_after": lambda t: {"woofer": t["woofer"], "x": t["woofer"], "tweeter": t["tweeter"]},
}


@pytest.mark.parametrize("layout", ["stereo", "mono"])
@pytest.mark.parametrize("change", sorted(_MAPS))
def test_a_map_names_every_role_and_only_outputs_of_this_speaker_under_their_own_role(tmp_path, layout, change):
    """Complete in both directions (ADR-0478 decision 2): on one side the misnamed entry
    first was admitted and the stray entry raised before; both now refuse."""
    topology, safety, targets, graph, program = _two_sided_take("active", layout=layout)
    admission = _admit_summed(tmp_path, topology, safety, _MAPS[change](targets), graph, program)
    assert admission.refusals == (ProgramAdmissionRefusal.TARGET_NOT_MAPPED,)


@pytest.mark.parametrize("names_the_rear", [True, False])
def test_a_rear_the_take_excites_is_emitted_and_admitted_un_muted(tmp_path, names_the_rear):
    """End to end on the REAL emitter path. A take measuring the rear drives it
    on its own program channel, so ADR-0316's terminal mute would record
    silence, and there is no document yet — the take exists to author one."""
    topology, safety, targets, graph = _rear_take_inputs(CARDIOID_TAKE)
    assert "as_out2_rear_pending_mute" not in yaml.safe_load(graph)["filters"]
    if not names_the_rear:
        # What the same emitter produces for a take that does not name the rear.
        graph = _mute_unfitted_rear_outputs(graph, _rear_pair("mono")[0])
        assert "as_out2_rear_pending_mute" in yaml.safe_load(graph)["filters"]
    program = _rear_take_program(CARDIOID_TAKE)
    wav = tmp_path / "branches.wav"
    write_program_wav(wav, program)
    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology, safety_profile=safety,
        role_targets=targets, session_volume_db=-20,
    )
    if not names_the_rear:
        assert ProgramAdmissionRefusal.GRAPH_NOT_PROVEN in admission.refusals
        return
    assert admission.allowed, admission.to_dict()
    assert {segment.role for segment in admission.segments} == set(CARDIOID_TAKE)
    # The door unlocks on the take's own evidence, never on the graph alone.
    unclaimed = classify_bass_extension_graph(
        topology, evidence_source="desired", graph_text=graph,
        applied_baseline_state={"recomposition_snapshot": {"bass_extension": {}}},
    )
    assert "rear_output_not_muted" in {issue["code"] for issue in unclaimed.issues}


def test_an_excited_rear_outside_its_role_chain_is_still_refused(tmp_path):
    """The evidence unlocks a PROOF, not the mute: a rear whose protection step
    no longer groups with its role's primary output is refused even when the
    take names it."""
    topology, _safety, _targets, emitted = _rear_take_inputs(CARDIOID_TAKE)
    payload = yaml.safe_load(emitted)
    step = next(s for s in payload["pipeline"]
                if s.get("type") == "Filter" and s.get("channels") == [0, 2])
    step["channels"] = [0]
    header = "\n".join(line for line in emitted.splitlines() if line.startswith("#"))
    graph = header + "\n" + yaml.safe_dump(payload, sort_keys=False)
    result = classify_bass_extension_graph(
        topology, evidence_source="desired", graph_text=graph,
        applied_baseline_state={"recomposition_snapshot": {"bass_extension": {}}},
        excited_target_ids=frozenset(CARDIOID_TAKE),
    )
    assert "excited_rear_unprotected" in {issue["code"] for issue in result.issues}


def test_a_measurement_program_graph_is_refused_by_its_own_name(tmp_path):
    """The protected-neutral emit is neither baseline-shaped nor a commissioning
    bring-up graph, so this door refuses it under one true code."""
    from jasper.active_speaker.measurement_emit import emit_measurement_graph

    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_floor=40, woofer_highpass=40, max_sweep_duration_s=4,
    )
    graph = emit_measurement_graph(MeasurementGraphProfile(
        _rear_pair("mono")[0], topology, CARDIOID_TAKE, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
        parked_target_ids=("tweeter",),
    ))
    result = classify_bass_extension_graph(
        topology, evidence_source="desired", graph_text=graph,
        applied_baseline_state={"recomposition_snapshot": {"bass_extension": {}}},
        excited_target_ids=frozenset(CARDIOID_TAKE),
    )
    assert {issue["code"] for issue in result.issues} == {"active_graph_program_shape_unproven"}


def _fresh_cardioid(monkeypatch, *, rear_calibration=None, woofer_peak=-30.0, tweeter_peak=-30.0):
    """A cardioid declared afresh, as after "Reset speaker setup": with no rear
    tune, its rear output ends in the pending mute (ADR-0316, #6113)."""
    topology, safety, targets = _profile_and_targets(
        rear=True, woofer_peak=woofer_peak, tweeter_peak=tweeter_peak, woofer_floor=20, woofer_highpass=20,
        woofer_upper=4000, max_sweep_duration_s=8)
    cardioid = _rear_pair("mono")[0]
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: {"driver_safety_profile": safety})
    monkeypatch.setattr(conductor_context, "ensure_crossover_preview_ready", lambda draft: None)
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", lambda topology: cardioid)
    context = conductor_context.resolve_conductor_context(
        {"active": True, "targets": {"drivers": active_driver_targets(topology)}}, topology=topology)
    profile = MeasurementGraphProfile(cardioid, topology, context.role_channels, ACTIVE_PCM,
                                      protection_sections_by_role=confirmed_protection_sections(safety, targets))
    return topology, safety, context, profile, replace(_trial_candidate(profile), rear_calibration=rear_calibration or {})


_FRONT = frozenset({"woofer", "tweeter"})
_REAR = "woofer:rear"
_BASS_BASE_CLEARS = ("room_correction", "bass_extension")


def _shipped_take(program, candidate_id):
    """The first take of a shipped preset on one named candidate, built as a run
    builds it, so what it clears is its program's (ADR-0436)."""
    return prepare_plan_captures(request_for_preset(preset(program), candidates=(candidate_id,)))[0].spec


#: Each program's takes on a fresh cardioid base, and the targets each excites:
#: speaker (check, measure, timing), every summed take (speaker candidates,
#: rear/express, rear/seat, room) and its probe, the branch takes,
#: front_rear/express, rear/pair and its probes, near-field and one-driver takes.
FRESH_CARDIOID_TAKES = {
    "speaker_check": (dict(graph_scope="drivers", program_phase="check"), _FRONT),
    "speaker_measure": (dict(graph_scope="drivers", program_phase="measure"), _FRONT),
    "speaker_timing": (dict(graph_scope="timing", program_phase="timing"), _FRONT),
    "summed": (dict(graph_scope="candidate", program_phase="lateral"), _FRONT),
    "summed_probe": (dict(graph_scope="candidate", program_phase="lateral", level_probe=True), _FRONT),
    "branches": (dict(graph_scope="candidate_branches", program_phase="lateral",
                      branch_target_ids=("woofer", "tweeter")), _FRONT),
    "front_rear": (partial(_shipped_take, "front_rear/express"), frozenset({"woofer", _REAR})),
    "rear_pair": (partial(_shipped_take, "rear/pair"), frozenset({"woofer", _REAR})),
    "rear_pair_probe_rear": (_REAR, frozenset({_REAR})),
    "rear_pair_probe_front": ("woofer", frozenset({"woofer"})),
    "nearfield_rear": (dict(graph_scope="drivers", program_phase="lateral", branch_target_ids=(_REAR,),
                            stimulus=preset("nearfield/each").stimulus), frozenset({_REAR})),
    "nearfield_front": (dict(graph_scope="drivers", program_phase="lateral", branch_target_ids=("woofer",),
                             stimulus=preset("nearfield/each").stimulus), frozenset({"woofer"})),
    "driver_tweeter": (dict(graph_scope="drivers", program_phase="lateral", branch_target_ids=("tweeter",)),
                       frozenset({"tweeter"})),
    "driver_rear": (dict(graph_scope="drivers", program_phase="lateral", branch_target_ids=(_REAR,)),
                    frozenset({_REAR})),
}


def _fresh_take(shape, candidate_id):
    if callable(shape):
        return shape(candidate_id)
    if isinstance(shape, str):  # one branch's probe of a rear/pair take, on the drivers graph
        return next(spec for spec in branch_probes(_shipped_take("rear/pair", candidate_id))
                    if spec.branch_target_ids == (shape,))
    if shape["graph_scope"] == "drivers":
        return MeasureSpec(kind="baseline", **shape)
    return MeasureSpec(kind="verify", candidate_id=candidate_id, **shape)


def _production_composer(tmp_path, fader, fresh, graph, reference):
    """The run host's composer over ``graph``, bound as a run binds it, and the
    artifacts it renders."""
    from jasper.web.correction_run_host import compose_plan_program  # lazy: the web host imports the engine under test

    topology, safety, context, candidate = fresh
    host = SimpleNamespace(excitation=replace(excitation_from_context(context), session_volume_db=fader),
                           gain_plan_db={"woofer": -40.0, "tweeter": -40.0}, set_program=lambda *args: None)
    paths: list = []
    compose = bind_program_composer(
        program_for_spec=lambda spec, level: compose_plan_program(host, spec, level),
        store=SimpleNamespace(bundle_dir=tmp_path, identify_artifact=paths.append),
        capture_session_id="fresh", cam_factory=lambda: None, config_dir=str(tmp_path), topology=topology,
        safety_profile=safety, role_targets=context.role_targets, graph_yaml=lambda: graph,
        level_reference_yaml=reference, roles=context.roles_bands,
        graph_evidence_for_spec=lambda spec: measurement_graph_evidence(
            scope=spec.graph_scope, candidate=candidate, cleared_layers=spec.cleared_layers))
    return compose, paths


def _split_sources(graph_text, output_index):
    entry, = (entry for name, mixer in yaml.safe_load(graph_text)["mixers"].items() if name.startswith("split_active_")
              for entry in mixer["mapping"] if entry["dest"] == output_index)
    return entry.get("sources") or []


@pytest.mark.parametrize("take", sorted(FRESH_CARDIOID_TAKES))
@pytest.mark.asyncio
async def test_a_fresh_cardioid_base_admits_every_take_with_its_muted_rear_parked(tmp_path, monkeypatch, take):
    """#6113: on a cardioid whose rear stays muted until cardioid tuning is
    applied, each program's take is built, composed and admitted the production
    way."""
    topology, safety, context, profile, candidate = _fresh_cardioid(monkeypatch)
    shape, excited = FRESH_CARDIOID_TAKES[take]
    spec = _fresh_take(shape, candidate.fingerprint)
    door = bind_measurement_graph(profile, camilla_factory=lambda: None, config_dir=tmp_path, candidate=candidate)
    door.select_scope(spec.graph_scope, spec.candidate_id, branch_channels_for(spec), spec.cleared_layers)
    fader = probe_fader_db(context.driver_caps_dbfs)

    async def admitted_pcm(graph, reference):
        compose, paths = _production_composer(tmp_path, fader, (topology, safety, context, candidate), graph, reference)
        played = await compose(spec=spec, level_db=fader)
        return await played.seams["readmit"](), (tmp_path / paths[-1]).read_bytes()

    graph = door.graph_yaml()
    admission, pcm = await admitted_pcm(graph, door.level_reference_yaml)

    assert admission.allowed, admission.to_dict()
    assert {segment.role for segment in admission.segments} == excited
    rear, = (target["output_index"] for target in active_driver_targets(topology)
             if target["target_fingerprint"] == context.role_targets[_REAR])
    assert bool(_split_sources(graph, rear)) == (_REAR in excited)
    unparked = graph if spec.graph_scope == "drivers" else compile_tuning_graph(
        profile, candidate, scope=spec.graph_scope, branch_channels=branch_channels_for(spec) or None,
        cleared_layers=spec.cleared_layers)
    assert (await admitted_pcm(unparked, compile_tuning_graph(profile, candidate)))[1] == pcm


_BASS_RESERVE_DB = dynamic_bass_gain_reserve_db(BASS_EXTENSION)
_BASS = {"bass_extension": BASS_EXTENSION}
#: A branch take on a cardioid: its (woofer, tweeter) caps and fader, the level each
#: branch asks alone and the sum asks, the layers its candidate carries, and where
#: each branch alone and the sum then play.
ALONE_CEILINGS = {
    # The tweeter's tighter cap holds a crossover take's woofer alone.
    "crossover, fixture caps": ("branches", (0.0, -65.0), -20.0, (-40.0, -50.0), -56.0, {}, (-45.01, -50.0), -56.0),
    "crossover, jts3-like caps": ("branches", (0.0, -25.0), 0.0, (-22.0, -40.0), -46.0, {}, (-25.01, -40.0), -46.0),
    # The rear pair shares its limits: the tweeter it does not play holds neither branch.
    "rear pair": ("rear_pair", (0.0, -65.0), -20.0, (-40.0, -30.0), -46.0, {}, (-40.0, -30.0), -46.0),
    # rear/pair clears the bass layer (ADR-0436); a pair take that keeps it, as
    # front_rear/express does, holds both branches to the boost its graph keeps on both
    # woofers (ADR-0359), and, where no other cap holds it lower, the sum too (ADR-0408).
    "front/rear pair, bass boost": ("front_rear", (-20.0, -25.0), 0.0, (-12.0, -12.0), -46.0, _BASS,
                                    (-20.01 - _BASS_RESERVE_DB,) * 2, -46.0),
    "front/rear pair, bass boost, a high probe": ("front_rear", (-20.0, -20.0), 0.0, (-12.0, -12.0), -18.0, _BASS,
                                                  (-20.01 - _BASS_RESERVE_DB,) * 2, -20.01 - _BASS_RESERVE_DB),
    # A re-tune: the rear stage the take clears plays the rear woofer far under the
    # raw rear the take plays, and holds neither branch under its probe (#6275).
    "rear pair, rear tune applied": ("rear_pair", (0.0, -25.0), 0.0, (-28.0, -14.0), -34.0,
                                     {"rear_calibration": _rear_document()}, (-28.0, -14.0), -34.0),
}


@pytest.mark.parametrize("case", sorted(ALONE_CEILINGS))
@pytest.mark.asyncio
async def test_each_branch_alone_plays_under_the_ceiling_admission_holds_its_take_to(tmp_path, monkeypatch, case):
    """ADR-0407: a branch take composed and admitted the production way plays each
    branch alone at its own level, under the tightest cap of the take's two
    branches less the bass reserve each output keeps.
    See ADR-0408, ADR-0386."""
    take, (woofer_cap, tweeter_cap), fader, levels, sum_dbfs, layers, alone, summed = ALONE_CEILINGS[case]
    topology, safety, context, profile, candidate = _fresh_cardioid(
        monkeypatch, woofer_peak=woofer_cap, tweeter_peak=tweeter_cap)
    candidate = replace(candidate, **layers)
    spec = replace(_fresh_take(FRESH_CARDIOID_TAKES[take][0], candidate.fingerprint), branch_levels_dbfs=levels)
    door = bind_measurement_graph(profile, camilla_factory=lambda: None, config_dir=tmp_path, candidate=candidate)
    door.select_scope(spec.graph_scope, spec.candidate_id, branch_channels_for(spec), spec.cleared_layers)
    compose, _paths = _production_composer(tmp_path, fader, (topology, safety, context, candidate),
                                           door.graph_yaml(), door.level_reference_yaml)

    played = await compose(spec=spec, level_db=fader, stimulus_dbfs=sum_dbfs)

    admission = await played.seams["readmit"]()
    assert admission.allowed, admission.to_dict()
    assert {segment.role: segment.gain_db for segment in played.program.stimulus_segments()
            if segment.kind == KIND_SWEEP} == pytest.approx(dict(zip(spec.branch_target_ids, alone)))
    assert played.program.segment("sweep_verify").gain_db == pytest.approx(summed)


def test_a_summed_take_that_feeds_its_muted_rear_still_refuses_and_names_it(tmp_path, monkeypatch):
    """The gate holds (#6113): the household's own graph feeds the rear it keeps
    muted, so a summed take through it refuses, and the refusal names the output
    it found muted, under its own incident and action."""
    topology, safety, context, profile, candidate = _fresh_cardioid(monkeypatch)
    graph = compile_tuning_graph(profile, candidate, scope="timing")
    program = replace(excitation_from_context(context), session_volume_db=-30.0).verify_program(courtesy_prelude=True)
    wav = tmp_path / "timing.wav"
    write_program_wav(wav, program)

    admission = readmit_summed_program_from_wav(
        program, wav, graph_yaml=graph, topology=topology, safety_profile=safety,
        role_targets=context.role_targets, session_volume_db=-30.0,
        graph_evidence=measurement_graph_evidence(scope="timing", candidate=candidate))

    assert admission.refusals == (ProgramAdmissionRefusal.GRAPH_NOT_PROVEN,)
    assert admission.to_dict()["muted_output"] == {"target_id": _REAR, "output_index": 2}
    assert admission_incident(ProgramPlaybackRefused(admission)) == REASON_PROGRAM_OUTPUT_MUTED
    action = REASON_REGISTRY[REASON_PROGRAM_OUTPUT_MUTED].next_action
    assert (action["id"], action["href"]) == ("measure_rear_woofer", "/sound/speaker/")


@pytest.mark.parametrize("scope, cleared", [("timing", ()), ("candidate", ()), ("candidate", _BASS_BASE_CLEARS)])
def test_the_park_changes_only_the_muted_rears_split_entry(monkeypatch, scope, cleared):
    """Parking the muted rear (#6113) empties its split entry and nothing else:
    the graph still passes its proof, and it carries its own charge, which is
    the unparked graph's (ADR-0385)."""
    topology, _safety, _context, profile, candidate = _fresh_cardioid(monkeypatch)
    unparked = compile_tuning_graph(profile, candidate, scope=scope, cleared_layers=cleared)
    parked = park_muted_outputs(unparked)
    expected = yaml.safe_load(unparked)
    for entry in expected["mixers"]["split_active_2way"]["mapping"]:
        if entry["dest"] == 2:
            entry["sources"] = []

    assert yaml.safe_load(parked) == expected
    assert desired_graph_approved(prove_desired_graph(topology, parked, snapshot=measurement_graph_evidence(
        scope=scope, candidate=candidate, cleared_layers=cleared)))
    assert charge_db(yaml.safe_load(parked)) == charge_db(yaml.safe_load(unparked)) == pytest.approx(
        graph_headroom_db(view_from_emitted_text(parked)))


def _shipped_scoped_variants(topology, roles_bands, candidate_id):
    """Every scoped graph the shipped presets this speaker offers play, at each
    layout they offer: its scope, branch pair and cleared layers."""
    targets = tuple(measurement_target_id(target["role"], target.get("output_variant") or "primary")
                    for target in active_driver_targets(topology))
    variants = set()
    for name in available_presets():
        for layout in preset(name).layouts:
            plan = run_preset(name, layout)
            if not offered_here(plan, programs=programs_for_topology(topology), targets=targets):
                continue
            request = request_for_preset(plan, candidates=(candidate_id,) if plan.regime == "branches" else (),
                                         mover=plan.mover or MOVER_HUMAN, targets=targets)
            variants |= {(capture.spec.graph_scope, tuple(branch_channels_for(capture.spec).items()),
                          capture.spec.cleared_layers)
                         for capture in prepare_plan_captures(request, roles_bands=roles_bands)
                         if capture.spec.graph_scope in CANDIDATE_SCOPES}
    return variants


@pytest.mark.parametrize("base", ["rear_tuned_cardioid", "two_way"])
def test_a_base_that_mutes_nothing_parks_nothing_for_any_shipped_take(monkeypatch, base):
    """#6113: a cardioid with its rear tune applied, or a two-way, has no output
    a take routes into a terminal mute, so every scoped graph of every shipped
    preset and layout is the one the door emitted before the park."""
    if base == "two_way":
        topology, safety, targets = _profile_and_targets(woofer_floor=20, woofer_highpass=20)
        profile = MeasurementGraphProfile(_preset(), topology, {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
                                          protection_sections_by_role=confirmed_protection_sections(safety, targets))
        candidate = _trial_candidate(profile)
    else:
        topology, _safety, _context, profile, candidate = _fresh_cardioid(monkeypatch, rear_calibration=_rear_document())
    variants = _shipped_scoped_variants(topology, tuple(_roles()), candidate.fingerprint)

    assert {scope for scope, _pair, _cleared in variants} == set(CANDIDATE_SCOPES)
    for scope, pair, cleared in sorted(variants):
        emitted = compile_tuning_graph(profile, candidate, scope=scope, branch_channels=dict(pair) or None,
                                       cleared_layers=cleared)
        assert park_muted_outputs(emitted) == emitted, (scope, pair, cleared)


@pytest.mark.parametrize("rear", [False, True])
@pytest.mark.parametrize("fader", [-16.7, -23.0, -30.0])
@pytest.mark.asyncio
async def test_take_composer_uses_installed_scope_gain_and_all_programs_remain_admitted(tmp_path, rear, fader, caplog):
    topology, safety, targets = _profile_and_targets(
        rear=rear, woofer_floor=30, woofer_upper=4000, tweeter_peak=0, max_sweep_duration_s=4)
    profile = MeasurementGraphProfile(
        _rear_pair("mono")[0] if rear else _preset(), topology,
        {"woofer": 0, "tweeter": 1}, ACTIVE_PCM,
        protection_sections_by_role=confirmed_protection_sections(safety, targets))
    stage = full_band_rear_document({}, {"gain_db": -0.84, "inverted": True, "delay_ms": 1.14})
    candidate = replace(_trial_candidate(profile, gain=-8), rear_calibration=stage if rear else {})
    graphs = {"candidate": compile_tuning_graph(profile, candidate),
              "drivers": emit_measurement_graph(profile),
              "timing": compile_tuning_graph(profile, candidate, scope="timing")}
    excitation = SessionExcitation(tuple(_roles()), {"woofer": 0, "tweeter": 0}, fader, 1600,
                                   {"woofer": 4, "tweeter": 4})
    gains = {"woofer": -12, "tweeter": -12}
    programs = partial(program_for_spec, excitation=excitation, gain_plan_db=gains)
    paths = []
    store = SimpleNamespace(bundle_dir=tmp_path, identify_artifact=lambda path: paths.append(path))
    caplog.set_level(logging.INFO, logger="jasper.active_speaker.crossover_v2.composition")
    for phase, scope in [("check", "drivers"), ("measure", "drivers"), ("verify", "timing"), ("verify", "candidate")]:
        caplog.clear()
        spec = MeasureSpec(kind="baseline", program_phase=phase, graph_scope=scope,
                           candidate_id=candidate.fingerprint if scope != "drivers" else "")
        gain = scope_gains_db(graphs[scope], graphs["candidate"], excitation.roles, topology=topology)
        expected = {"drivers": {"woofer": 5.774908 if rear else 1.826408,
                                "tweeter": 7.076369 if rear else 3.127869},
                    "timing": {"woofer": 0.542875, "tweeter": 0.081768},
                    "candidate": {"woofer": 0.0, "tweeter": 0.0}}[scope]
        if rear and scope != "candidate":
            expected["woofer:rear"] = 0.0
        assert gain == pytest.approx(expected, abs=0.00001)
        compose = bind_program_composer(
            program_for_spec=lambda spec, level: programs(spec, stimulus_dbfs=level),
            store=store, capture_session_id="level", cam_factory=lambda: None,
            config_dir=str(tmp_path), topology=topology, safety_profile=safety, role_targets=targets,
            graph_yaml=lambda: graphs[scope], level_reference_yaml=graphs["candidate"], roles=excitation.roles)
        played = await compose(spec=spec, level_db=fader)
        reference = programs(replace(spec, scope_gains_db={}))
        if phase != "measure":
            fields = event_fields(caplog, "active_speaker.scope_level")
            assert (fields["scope"], fields["phase"]) == (scope, phase)
            assert ast.literal_eval(fields["scope_gains_db"]) == ({} if scope == "candidate" else gain)
        else:
            assert not event_records(caplog, "active_speaker.scope_level")
        if phase == "measure":
            assert reference.stimulus_id == played.program.stimulus_id
        for before, after in zip(reference.stimulus_segments(), played.program.stimulus_segments()):
            backoff = 0 if phase == "measure" else gain[before.role] if phase == "check" else max(gain.values())
            assert before.effective_peak_dbfs - after.effective_peak_dbfs == pytest.approx(max(0, backoff))
        kwargs = dict(topology=topology, safety_profile=safety, role_targets=targets, session_volume_db=fader)
        if scope == "drivers":
            admission = readmit_program_from_wav(played.program, tmp_path / paths[-1], **kwargs)
        else:
            admission = readmit_summed_program_from_wav(
                played.program, tmp_path / paths[-1], graph_yaml=graphs[scope],
                graph_evidence=measurement_graph_evidence(scope=scope, candidate=candidate), **kwargs)
        assert admission.allowed, admission.refusals


def test_the_bytes_leg_is_vacuous_for_the_wizard_summed_program():
    program = build_verify_program(2000.0, gain_db=-20.0, downstream_gain_db=-10.0)
    assert all(not s.is_gated for s in program.stimulus_segments())
    assert _gate_leak_refusals(program, render_program_pcm(program)) == []


def test_the_bytes_leg_is_vacuous_for_per_driver_programs():
    topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    program = build_measure_program(
        {"woofer": -6.0, "tweeter": -46.0},
        [RoleBand("woofer", 0, FrequencyBand(500.0, 1600.0)),
         RoleBand("tweeter", 1, FrequencyBand(1600.0, 10_000.0))],
        downstream_gain_db=sv,
    )
    assert all(not s.is_gated for s in program.stimulus_segments())
    assert _gate_leak_refusals(program, render_program_pcm(program)) == []
    assert _admit(program, topology=topology, safety_profile=profile,
                  role_targets=targets, session_volume_db=sv).allowed
