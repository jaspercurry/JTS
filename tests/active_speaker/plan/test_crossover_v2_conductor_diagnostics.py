# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import numpy as np
import pytest

from jasper.active_speaker.graph.branch_chain import confirmed_protection_sections
from jasper.active_speaker.drivers.branch_fit import LINEARIZATION_MIN_PAIRED_OCCURRENCES
from jasper.active_speaker.drivers.branch_fit import compose_sigma_db as _compose_sigma_db
from jasper.active_speaker.plan.phases import PHASE_CHECK, PHASE_MEASURE, PHASE_VERIFY
from jasper.active_speaker.run.analysis_session import CrossoverV2Session
from jasper.active_speaker.plan.stimuli import GAIN_CAP_BACKOFF_DB, PILOT_LEVEL_DELTA_DB
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.evidence_reasons import REASON_FIT_TOO_FEW_SWEEPS, EvidenceUnavailable
from jasper.audio_measurement.stimulus.program import RoleBand, BASE_STIMULUS_PEAK_DBFS
from jasper.audio_measurement.program_analysis.model import ProgramAnalysis
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from tests.crossover_v2_fixtures import (
    FC_HZ,
    FakeSeams,
    SESSION,
    _check_analysis_with_solves,
    _conductor,
    _phase_program,
    _pilot_obs,
    _preset,
    _resp_with_repeats,
    _run_phase,
)


# The play seam of the fake session runs no admission, so a program that ignores the
# driver caps passes the other tests. These tests run the real admission.


def _profiled_conductor(*, woofer_peak: float, tweeter_peak: float):
    from tests.crossover_v2_fixtures import SESSION_VOLUME_DB
    from tests.active_speaker.capture.test_active_speaker_program_admission import _profile_and_targets

    topology, profile, targets = _profile_and_targets(
        woofer_peak=woofer_peak, tweeter_peak=tweeter_peak
    )
    sv = SESSION_VOLUME_DB
    caps = {"woofer": float(woofer_peak), "tweeter": float(tweeter_peak)}
    roles = [
        RoleBand("woofer", 0, FrequencyBand(500.0, 1600.0)),
        RoleBand("tweeter", 1, FrequencyBand(1600.0, 10000.0)),
    ]
    c = CrossoverV2Session(
        session_id=SESSION,
        source_preset=_preset(),
        roles_bands=roles,
        fc_hz=FC_HZ,
        driver_caps_dbfs=caps,
        session_volume_db=sv,
        analyze=FakeSeams().analyze,
        index_phase_map={1: PHASE_CHECK, 2: PHASE_MEASURE, 3: PHASE_VERIFY},
        driver_spacing_m=0.15,
        measurement_protection_sections_by_role=confirmed_protection_sections(profile, targets),
    )
    return c, topology, profile, targets, sv


@pytest.mark.parametrize(
    "woofer_peak,tweeter_peak",
    # Declared peak caps in dBFS, with the tweeter's far below the woofer's.
    [(0.0, -65.0), (-8.0, -65.0)],
)
def test_composed_programs_admit_at_shaped_caps(tmp_path, woofer_peak, tweeter_peak):
    """Driver caps: admission checks CHECK and MEASURE; VERIFY has only its clamp."""
    from jasper.active_speaker.capture.admission import (
        ProgramAdmissionError,
        readmit_program_from_wav,
    )
    from jasper.audio_measurement.stimulus.program import write_program_wav

    c, topology, profile, targets, sv = _profiled_conductor(
        woofer_peak=woofer_peak, tweeter_peak=tweeter_peak
    )

    def _admit(program):
        wav = tmp_path / "program.wav"
        write_program_wav(wav, program)
        return readmit_program_from_wav(
            program, wav, topology=topology, safety_profile=profile,
            role_targets=targets, session_volume_db=sv,
        )

    adm_check = _admit(_phase_program(c, PHASE_CHECK))
    assert adm_check.allowed, adm_check.refusals

    _run_phase(c, 1, 1)
    adm_measure = _admit(_phase_program(c, PHASE_MEASURE))
    assert adm_measure.allowed, adm_measure.refusals

    # VERIFY has no admission path by design, so its clamp is the only guard.
    with pytest.raises(ProgramAdmissionError):
        _admit(_phase_program(c, PHASE_VERIFY))
    binding_cap = min(woofer_peak, tweeter_peak)
    for seg in _phase_program(c, PHASE_VERIFY).stimulus_segments():
        assert seg.effective_peak_dbfs <= binding_cap + 1e-9


def test_check_pilot_pairs_preserve_delta_and_degrade_honestly():
    """The pair keeps its 10 dB delta after both level bounds."""
    c, _topology, _profile, _targets, _sv = _profiled_conductor(
        woofer_peak=-8.0, tweeter_peak=-65.0
    )
    check = _phase_program(c, PHASE_CHECK)

    w_hi = check.segment("pilot_woofer_hi")
    w_lo = check.segment("pilot_woofer_lo")
    assert w_hi.gain_db <= BASE_STIMULUS_PEAK_DBFS
    assert w_hi.gain_db - w_lo.gain_db == pytest.approx(PILOT_LEVEL_DELTA_DB)

    t_hi = check.segment("pilot_tweeter_hi")
    t_lo = check.segment("pilot_tweeter_lo")
    assert t_hi.gain_db < BASE_STIMULUS_PEAK_DBFS
    assert t_hi.gain_db - t_lo.gain_db == pytest.approx(PILOT_LEVEL_DELTA_DB)
    assert t_hi.effective_peak_dbfs == pytest.approx(-65.0 - GAIN_CAP_BACKOFF_DB)


def test_verify_pilot_pair_preserves_delta_after_clamp():
    """The clamp must not press the pair to one level."""
    c, _topology, _profile, _targets, sv = _profiled_conductor(
        woofer_peak=-8.0, tweeter_peak=-65.0
    )
    verify = _phase_program(c, PHASE_VERIFY)
    v_hi = verify.segment("pilot_summed_hi")
    v_lo = verify.segment("pilot_summed_lo")
    assert v_hi.gain_db - v_lo.gain_db == pytest.approx(PILOT_LEVEL_DELTA_DB)
    assert v_hi.effective_peak_dbfs <= -65.0 + 1e-9
    assert verify.segment("sweep_verify").effective_peak_dbfs <= -65.0 + 1e-9


def test_uncapped_check_program_would_be_refused_regression(tmp_path):
    """Driver caps: without a level per role the program is over the tweeter's cap."""
    from jasper.active_speaker.capture.admission import (
        ProgramAdmissionRefusal,
        readmit_program_from_wav,
    )
    from jasper.audio_measurement.stimulus.program import build_check_program, write_program_wav

    c, topology, profile, targets, sv = _profiled_conductor(
        woofer_peak=-8.0, tweeter_peak=-65.0
    )
    uncapped = build_check_program(c._roles, downstream_gain_db=sv)  # no level per role
    wav = tmp_path / "uncapped.wav"
    write_program_wav(wav, uncapped)
    adm = readmit_program_from_wav(
        uncapped, wav, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert not adm.allowed
    assert ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP in adm.refusals


def test_verify_wav_rendered_sample_peak_respects_min_cap(tmp_path):
    """Driver caps: nothing admits VERIFY again at play time, so test the samples that
    the speaker would play. 0.1 dB covers the int16 rounding."""
    import math as _math

    from scipy.io import wavfile

    from jasper.audio_measurement.stimulus.program import write_program_wav

    c, _topology, _profile, _targets, sv = _profiled_conductor(
        woofer_peak=-8.0, tweeter_peak=-65.0
    )
    wav = tmp_path / "verify_program.wav"
    write_program_wav(wav, _phase_program(c, PHASE_VERIFY))
    rate, data = wavfile.read(str(wav))
    assert rate == _phase_program(c, PHASE_VERIFY).sample_rate_hz
    peak = float(np.max(np.abs(data.astype(np.float64) / 32767.0)))
    assert peak > 0.0
    peak_dbfs = 20.0 * _math.log10(peak)
    binding_cap = -65.0
    assert peak_dbfs + sv <= binding_cap + 0.1
    # The clamp aims at the cap, not at silence.
    assert peak_dbfs + sv >= binding_cap - 1.0


def test_jts3_derived_hf_ceiling_drives_production_conductor_composition(tmp_path):
    from jasper.active_speaker.declaration.excitation_limits import (
        resolve_driver_excitation_ceilings,
    )
    from jasper.active_speaker.capture.admission import readmit_program_from_wav
    from jasper.audio_measurement.stimulus.program import write_program_wav

    from tests.crossover_v2_fixtures import SESSION_VOLUME_DB
    from tests.active_speaker.capture.test_active_speaker_program_admission import _profile_and_targets

    # Epique E150HE-44 woofer and B&C DE250-8 tweeter.
    topology, profile, targets = _profile_and_targets(
        woofer_peak=-8.0, tweeter_peak=None, sensitivities={"woofer": 83.3, "tweeter": 108.5},
    )
    # The production path to the caps.
    caps = {}
    for role, fingerprint in targets.items():
        _band, cap = resolve_driver_excitation_ceilings(
            profile,
            fingerprint,
        )
        caps[role] = float(cap)
    # -33.2 is -8 less the 25.2 dB between the two sensitivities.
    assert caps == {"woofer": -8.0, "tweeter": pytest.approx(-33.2)}
    sv = SESSION_VOLUME_DB

    roles = [
        RoleBand("woofer", 0, FrequencyBand(500.0, 1600.0)),
        RoleBand("tweeter", 1, FrequencyBand(1600.0, 10000.0)),
    ]
    c = CrossoverV2Session(
        session_id=SESSION,
        source_preset=_preset(),
        roles_bands=roles,
        fc_hz=FC_HZ,
        driver_caps_dbfs=caps,
        session_volume_db=sv,
        analyze=FakeSeams().analyze,
        index_phase_map={1: PHASE_CHECK, 2: PHASE_MEASURE, 3: PHASE_VERIFY},
        driver_spacing_m=0.15,
        measurement_protection_sections_by_role=confirmed_protection_sections(profile, targets),
    )
    t_hi = _phase_program(c, PHASE_CHECK).segment("pilot_tweeter_hi")
    assert t_hi.effective_peak_dbfs == pytest.approx(-33.2 - GAIN_CAP_BACKOFF_DB)
    wav = tmp_path / "check.wav"
    write_program_wav(wav, _phase_program(c, PHASE_CHECK))
    adm = readmit_program_from_wav(
        _phase_program(c, PHASE_CHECK), wav, topology=topology, safety_profile=profile,
        role_targets=targets, session_volume_db=sv,
    )
    assert adm.allowed, adm.refusals
    facts = {f.role: f for f in adm.channels}
    assert facts["tweeter"].cap_dbfs == pytest.approx(-33.2)


def test_check_priors_carry_fc_for_the_measure_level_solve():
    """The gain solve needs Fc: a band inside the crossover overlap has another SNR
    requirement (#1825)."""
    fakes = FakeSeams()
    c = _conductor(fakes)
    _run_phase(c, 1, 1)
    phase, _prog_phase, _result, priors, _geometry = fakes.analyzed[0]
    assert phase == "check"
    assert priors.crossover_fc_hz == pytest.approx(FC_HZ)


def test_check_pilot_delta_is_the_delta_measure_pilots_actually_use():
    """CHECK reserves its pilot floor from its own delta, so MEASURE must drop its
    quiet pilot by the same amount (#1825)."""

    fakes = FakeSeams()
    fakes.check = _check_analysis_with_solves
    c = _conductor(fakes)

    check = _phase_program(c, "check")
    for role in ("woofer", "tweeter"):
        lo = check.segment(f"pilot_{role}_lo")
        hi = check.segment(f"pilot_{role}_hi")
        assert hi.gain_db - lo.gain_db == pytest.approx(PILOT_LEVEL_DELTA_DB)

    assert _run_phase(c, 1, 1).ok is True
    measure = _phase_program(c, "measure")
    m_lo = measure.segment("pilot_woofer_lo")
    m_hi = measure.segment("pilot_woofer_hi")
    assert m_hi.gain_db - m_lo.gain_db == pytest.approx(PILOT_LEVEL_DELTA_DB)


def test_measure_program_keeps_solved_gains_per_role_and_identical_per_repeat():
    """The drift estimator needs bit-identical repeats of one role."""
    fakes = FakeSeams()
    fakes.check = _check_analysis_with_solves
    c = _conductor(fakes)
    assert _run_phase(c, 1, 1).ok is True
    measure = _phase_program(c, "measure")
    w_gains = {
        measure.segment(sid).gain_db
        for sid in ("sweep_w", "sweep_w_rep", "sweep_w_rep2")
    }
    t_gains = {
        measure.segment(sid).gain_db
        for sid in ("sweep_t", "sweep_t_rep", "sweep_t_rep2")
    }
    assert len(w_gains) == 1 and len(t_gains) == 1
    assert w_gains != t_gains


@pytest.mark.parametrize("own_repeats,sibling_repeats", [(1, 4), (4, 1)], ids=["own", "sibling"])
def test_compose_sigma_db_refuses_when_either_driver_is_under_the_paired_floor(own_repeats, sibling_repeats):
    """The floor holds for the pair, not per driver (ADR-0435)."""
    own = _resp_with_repeats("woofer", own_repeats)
    sibling = _resp_with_repeats("tweeter", sibling_repeats)
    with pytest.raises(EvidenceUnavailable) as refused:
        _compose_sigma_db(own, sibling, tier="reference", valid_band_hz=(150.0, 4000.0))
    assert (refused.value.reason, refused.value.detail) == (REASON_FIT_TOO_FEW_SWEEPS, {
        "occurrences": {"woofer": own_repeats + 1, "tweeter": sibling_repeats + 1},
        "value": min(own_repeats, sibling_repeats) + 1, "limit": LINEARIZATION_MIN_PAIRED_OCCURRENCES, "unit": "sweeps"})


def test_compose_sigma_db_returns_array_when_both_meet_threshold():
    own = _resp_with_repeats("woofer", 2)  # 3 in all, just enough
    sibling = _resp_with_repeats("tweeter", 2)
    sigma = _compose_sigma_db(own, sibling, tier="reference", valid_band_hz=(150.0, 4000.0))
    assert sigma is not None
    assert not np.isnan(sigma).any()


def test_compose_sigma_db_floors_at_the_tiers_own_tolerable_value():
    """Identical repeats have a sigma near 0; the consumer tier floors it at 1.0 dB."""
    own = _resp_with_repeats("woofer", 2)
    sibling = _resp_with_repeats("tweeter", 2)
    sigma = _compose_sigma_db(own, sibling, tier="consumer", valid_band_hz=(150.0, 4000.0))
    assert sigma is not None
    assert np.all(sigma >= 1.0 - 1e-9)
    assert np.allclose(sigma, 1.0, atol=1e-6)


def test_compose_sigma_db_floor_is_behaviorally_inert_on_repeatability_limit():
    """A sigma at or below the tolerable value already puts ``repeatability_limit`` at
    its ceiling, so the floor cannot change the envelope."""
    from jasper.active_speaker.drivers.envelope import compute_sigma_curve, repeatability_limit

    own = _resp_with_repeats("woofer", 2)
    sibling = _resp_with_repeats("tweeter", 2)
    floored = _compose_sigma_db(own, sibling, tier="reference", valid_band_hz=(150.0, 4000.0))
    raw = compute_sigma_curve(own, valid_band_hz=(150.0, 4000.0))
    assert floored is not None and raw is not None
    assert not np.allclose(floored, raw)
    limit_floored = repeatability_limit(floored, tier="reference")
    limit_raw = repeatability_limit(raw, tier="reference")
    np.testing.assert_allclose(limit_floored, limit_raw)


@pytest.mark.parametrize(
    ("levels", "grades", "status"),
    [([], [], None), ([-24.0], ["usable"], "usable"),
     ([-24.0, -50.0], ["usable", "low"], "low"),
     ([-24.0, -72.0], ["usable", "too_quiet"], "too_quiet"),
     ([-72.0, -10.0], ["too_quiet", "too_loud"], "too_loud"),
     ([-10.0, -72.0], ["too_loud", "too_quiet"], "too_loud")],
)
def test_analysis_owns_mic_grades(monkeypatch, levels, grades, status):
    program = _phase_program(_conductor(FakeSeams()), PHASE_CHECK)
    monkeypatch.setattr(
        "jasper.audio_measurement.program_analysis.dispatch._analyze_check",
        lambda *args: ProgramAnalysis(
            program.phase, program.stimulus_id, (),
            pilots=tuple(_pilot_obs(str(index), peak_hi_dbfs=level, mic_meter_status=None)
                         for index, level in enumerate(levels)),
        ),
    )
    analysis = analyze_program_capture(program, np.zeros(program.total_samples), program.sample_rate_hz)
    assert [pilot.mic_meter_status for pilot in analysis.pilots] == grades
    assert analysis.mic_meter_status == status
