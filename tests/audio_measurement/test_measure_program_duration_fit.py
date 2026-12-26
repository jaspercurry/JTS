# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The MEASURE composer fits each sweep to the duration limit that admission judges
it against (#2921)."""
from __future__ import annotations

import logging

import pytest

from jasper.active_speaker.declaration.driver_safety import compute_driver_safety_profile
from jasper.active_speaker.declaration.excitation_limits import effective_sweep_duration_limit_s
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.capture.admission import (
    ProgramAdmissionRefusal,
    readmit_program_from_wav,
)
from jasper.active_speaker.declaration.sweep_bounds import driver_sweep_duration_s
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.stimulus.excitation import SWEEPS_PER_TAKE
from jasper.audio_measurement.stimulus.program import (
    DEFAULT_TWEETER_SWEEP_S,
    DEFAULT_WOOFER_SWEEP_S,
    RoleBand,
    build_measure_program,
    write_program_wav,
)
from jasper.platform.biquad import RESPONSE_SAMPLE_RATE_HZ as PROGRAM_SAMPLE_RATE_HZ
from jasper.audio_measurement.stimulus.sweep import (
    phase_closing_duration_s,
    synchronized_sweep_metadata,
)
from tests._log_events import event_fields, event_records
from tests.active_speaker_fixtures import mono_output_topology
from tests.measurement_session_fixtures import SESSION_VOLUME_DB

#: A 4 s request over the woofer's band realizes above 4 s.
WOOFER_BAND_HZ = (150.0, 4000.0)
TWEETER_BAND_HZ = (1600.0, 20_000.0)


def _profile_and_targets(
    *,
    woofer_max_sweep_s: float = 4,
    tweeter_max_sweep_s: float = 6,
):
    topology = mono_output_topology()

    def _limits(peak: float, max_sweep_s: float) -> dict[str, object]:
        return {
            "max_effective_peak_dbfs": peak,
            "max_sweep_duration_s": max_sweep_s,
        }

    settings = {
        "drivers": [
            {
                "hard_excitation_band_hz": [100, 20_000],
                "measurement_band_hz": [100, 10_000],
                "level_duration_limits": _limits(0.0, woofer_max_sweep_s),
                "target_id": "mono:woofer",
                "role": "woofer",
                "model": "W",
                "required_protection_filters": [
                    {
                        "kind": "lowpass",
                        "cutoff_hz": 3000,
                        "minimum_slope_db_per_octave": 24,
                    }
                ],
                "cabinet": {
                    "enclosure_kind": "sealed",
                    "radiator_count": 1,
                    "baffle_width_mm": 210,
                },
            },
            {
                "hard_excitation_band_hz": [1500, 22_000],
                "measurement_band_hz": [1500, 20_000],
                "level_duration_limits": _limits(-65.0, tweeter_max_sweep_s),
                "target_id": "mono:tweeter",
                "role": "tweeter",
                "model": "T",
                "recommended_highpass_hz": 1500,
                "required_protection_filters": [
                    {
                        "kind": "highpass",
                        "cutoff_hz": 5000,
                        "minimum_slope_db_per_octave": 24,
                    }
                ],
                "cabinet": {
                    "enclosure_kind": "sealed",
                    "radiator_count": 1,
                },
            },
        ],
        "crossover_candidates": [],
    }
    profile = compute_driver_safety_profile(
        topology,
        manual_settings=settings,
        driver_research=None,
    )
    targets = {
        t["role"]: t["target_fingerprint"] for t in active_driver_targets(topology)
    }
    return topology, profile, targets


def _roles() -> list[RoleBand]:
    return [
        RoleBand("woofer", 0, FrequencyBand(*WOOFER_BAND_HZ)),
        RoleBand("tweeter", 1, FrequencyBand(*TWEETER_BAND_HZ)),
    ]


def _limits_for(profile, targets) -> dict[str, float]:
    """From the SAME owner that the admission gate reads."""
    return {
        role: effective_sweep_duration_limit_s(profile, targets[role])
        for role in ("woofer", "tweeter")
    }


def _admit(topology, profile, targets, program, session_volume_db):
    """Through the production play-time door: write a WAV and read it back."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpdir:
        wav = Path(tmpdir) / "program.wav"
        write_program_wav(wav, program)
        return readmit_program_from_wav(
            program,
            wav,
            topology=topology,
            safety_profile=profile,
            role_targets=targets,
            session_volume_db=session_volume_db,
        )


def _compose(gains, session_volume_db, limits=None):
    return build_measure_program(
        gains,
        _roles(),
        sweep_duration_limits_s=limits,
        downstream_gain_db=session_volume_db,
    )


def _sweep_duration_s(program, segment_id: str) -> float:
    return program.segment(segment_id).n_samples / PROGRAM_SAMPLE_RATE_HZ


def test_the_woofer_sweep_that_overshot_a_four_second_limit_is_now_admitted():
    topology, profile, targets = _profile_and_targets()
    limits = _limits_for(profile, targets)
    assert limits["woofer"] == 4.0
    sv = SESSION_VOLUME_DB
    gains = {"woofer": -6.0, "tweeter": -46.0}

    unfitted = _compose(gains, sv)
    fitted = _compose(gains, sv, limits)

    # The nominal request realizes ABOVE the limit, so admission refuses it.
    assert _sweep_duration_s(unfitted, "sweep_w") > limits["woofer"]
    refused = _admit(topology, profile, targets, unfitted, sv)
    assert not refused.allowed
    assert ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS in refused.refusals

    assert _sweep_duration_s(fitted, "sweep_w") <= limits["woofer"]
    admitted = _admit(topology, profile, targets, fitted, sv)
    assert admitted.allowed, admitted.refusals
    assert all(seg.execution_allowed for seg in admitted.segments)


def test_every_repeat_of_a_fitted_sweep_is_the_same_length():
    """The repeats are the in-capture drift estimator, so their lengths must match."""
    _topology, profile, targets = _profile_and_targets()
    sv = SESSION_VOLUME_DB
    fitted = _compose(
        {"woofer": -6.0, "tweeter": -46.0}, sv, _limits_for(profile, targets),
    )
    lengths = {
        _sweep_duration_s(fitted, seg_id)
        for seg_id in ("sweep_w", "sweep_w_rep", "sweep_w_rep2")
    }
    assert len(lengths) == 1


def test_the_fitted_length_closes_its_phase():
    """A whole number of cycles at f1 keeps each harmonic in phase with the sweep."""
    fitted_s = phase_closing_duration_s(
        *WOOFER_BAND_HZ, at_or_below_s=4.0, sample_rate=PROGRAM_SAMPLE_RATE_HZ,
    )
    meta = synchronized_sweep_metadata(
        f1=WOOFER_BAND_HZ[0],
        f2=WOOFER_BAND_HZ[1],
        duration_approx_s=fitted_s,
        sample_rate=PROGRAM_SAMPLE_RATE_HZ,
    )
    assert meta.duration_s == pytest.approx(fitted_s, abs=1e-12)
    cycles_at_f1 = meta.L * WOOFER_BAND_HZ[0]
    assert cycles_at_f1 == pytest.approx(round(cycles_at_f1), abs=1e-9)


def test_the_fit_gives_up_a_hundredth_of_a_decibel_of_energy():
    import math

    nominal = synchronized_sweep_metadata(
        f1=WOOFER_BAND_HZ[0], f2=WOOFER_BAND_HZ[1],
        duration_approx_s=DEFAULT_WOOFER_SWEEP_S,
        sample_rate=PROGRAM_SAMPLE_RATE_HZ,
    ).duration_s
    fitted = phase_closing_duration_s(
        *WOOFER_BAND_HZ, at_or_below_s=DEFAULT_WOOFER_SWEEP_S,
        sample_rate=PROGRAM_SAMPLE_RATE_HZ,
    )
    assert nominal == pytest.approx(4.005766, abs=5e-7)
    assert fitted == pytest.approx(3.983876, abs=5e-7)
    # The step is exactly one cycle at f1 -- ln(f2/f1)/f1.
    quantum_s = math.log(WOOFER_BAND_HZ[1] / WOOFER_BAND_HZ[0]) / WOOFER_BAND_HZ[0]
    assert quantum_s == pytest.approx(0.02189, abs=5e-6)
    assert nominal - fitted == pytest.approx(quantum_s, abs=1e-9)
    cost_db = -10.0 * math.log10(fitted / nominal)
    assert cost_db == pytest.approx(0.0238, abs=5e-5)


def test_the_declaration_the_research_prompt_asks_for_composes_admissibly():
    topology, profile, targets = _profile_and_targets(
        woofer_max_sweep_s=4, tweeter_max_sweep_s=4,
    )
    limits = _limits_for(profile, targets)
    assert limits == {"woofer": 4.0, "tweeter": 4.0}
    assert DEFAULT_WOOFER_SWEEP_S == 4.0

    sv = SESSION_VOLUME_DB
    gains = {"woofer": -6.0, "tweeter": -46.0}
    assert not _admit(
        topology, profile, targets, _compose(gains, sv), sv,
    ).allowed
    assert _admit(
        topology, profile, targets, _compose(gains, sv, limits), sv,
    ).allowed


def test_about_half_of_plausible_woofer_bands_round_the_nominal_request_up():
    """The collision is systemic, not one unlucky band."""
    def _realizes_above(f1: float, f2: float, request_s: float) -> bool:
        return synchronized_sweep_metadata(
            f1=f1, f2=f2, duration_approx_s=request_s,
            sample_rate=PROGRAM_SAMPLE_RATE_HZ,
        ).duration_s > request_s

    woofer = [
        (f1, f2)
        for f1 in range(150, 501, 10)
        for f2 in range(1000, 8001, 250)
    ]
    assert len(woofer) == 1044
    over = sum(_realizes_above(f1, f2, DEFAULT_WOOFER_SWEEP_S) for f1, f2 in woofer)
    assert over == 535

    tweeter = [
        (f1, f2)
        for f1 in range(1000, 3001, 100)
        for f2 in range(12_000, 20_001, 500)
    ]
    # The tweeter's grid rounds up too, above its OWN 3 s request.
    assert any(
        _realizes_above(f1, f2, DEFAULT_TWEETER_SWEEP_S) for f1, f2 in tweeter
    )
    # The 3 s nominal is a second under the 4 s code-side ceiling, so no pair realizes
    # past it.
    assert not any(
        synchronized_sweep_metadata(
            f1=f1, f2=f2, duration_approx_s=DEFAULT_TWEETER_SWEEP_S,
            sample_rate=PROGRAM_SAMPLE_RATE_HZ,
        ).duration_s > driver_sweep_duration_s("tweeter")
        for f1, f2 in tweeter
    )


def test_the_tweeter_fits_its_code_side_four_second_ceiling():
    """No declaration can raise this one: the ceiling is code-side."""
    topology, profile, targets = _profile_and_targets(tweeter_max_sweep_s=20)
    limits = _limits_for(profile, targets)
    assert driver_sweep_duration_s("tweeter") == 4.0
    assert limits["tweeter"] == 4.0

    sv = SESSION_VOLUME_DB
    fitted = _compose({"woofer": -6.0, "tweeter": -46.0}, sv, limits)

    assert _sweep_duration_s(fitted, "sweep_t") <= limits["tweeter"]
    admitted = _admit(topology, profile, targets, fitted, sv)
    assert admitted.allowed, admitted.refusals


def test_a_tweeter_declaration_below_its_nominal_sweep_is_fitted_too():
    """The 3 s nominal clears the 4 s ceiling, so only a DECLARED limit below 3 s makes
    the tweeter's fit act."""
    topology, profile, targets = _profile_and_targets(tweeter_max_sweep_s=2)
    limits = _limits_for(profile, targets)
    assert limits["tweeter"] == 2.0

    sv = SESSION_VOLUME_DB
    gains = {"woofer": -6.0, "tweeter": -46.0}

    unfitted = _compose(gains, sv)
    assert _sweep_duration_s(unfitted, "sweep_t") > limits["tweeter"]
    assert not _admit(topology, profile, targets, unfitted, sv).allowed

    fitted = _compose(gains, sv, limits)
    assert _sweep_duration_s(fitted, "sweep_t") <= limits["tweeter"]
    assert _admit(topology, profile, targets, fitted, sv).allowed


def test_the_production_composer_admits_the_shape_it_actually_plays():
    """Through ``SessionExcitation.measure_program``, pilots and ambient window
    included."""
    from jasper.active_speaker.plan.stimuli import SessionExcitation
    from jasper.active_speaker.declaration.excitation_limits import (
        resolve_driver_excitation_ceilings,
    )

    topology, profile, targets = _profile_and_targets(
        woofer_max_sweep_s=4, tweeter_max_sweep_s=4,
    )
    limits = _limits_for(profile, targets)
    sv = SESSION_VOLUME_DB
    roles = []
    caps = {}
    for channel, role in enumerate(("woofer", "tweeter")):
        band, cap = resolve_driver_excitation_ceilings(
            profile, targets[role],
        )
        roles.append(RoleBand(role, channel, band))
        caps[role] = float(cap)

    def _measure(sweep_duration_limits_s):
        return SessionExcitation(
            roles=tuple(roles),
            caps_dbfs=caps,
            session_volume_db=sv,
            fc_hz=1600.0,
            sweep_duration_limits_s=sweep_duration_limits_s,
        ).measure_program({role: caps[role] for role in caps}, courtesy_prelude=False, repeat_count=SWEEPS_PER_TAKE)

    refused = _admit(topology, profile, targets, _measure({}), sv)
    assert not refused.allowed
    assert ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS in refused.refusals

    admitted = _admit(topology, profile, targets, _measure(limits), sv)
    assert admitted.allowed, admitted.refusals
    assert all(seg.execution_allowed for seg in admitted.segments)
    # The pilots are 0.8 s stimuli: the fit must not touch them.
    pilots = [seg for seg in admitted.segments if seg.segment_id.startswith("pilot_")]
    assert pilots and all(seg.execution_allowed for seg in pilots)


@pytest.mark.parametrize(
    "limits",
    [
        pytest.param(None, id="no-limits"),
        pytest.param({}, id="empty-mapping"),
        pytest.param({"woofer": 12.0, "tweeter": 12.0}, id="ample-limits"),
    ],
)
def test_the_fit_is_byte_inert_when_the_limits_leave_room(limits):
    """Byte equality: a before/after verdict is anchored on a stimulus_id comparison."""
    gains = {"woofer": -6.0, "tweeter": -46.0}
    assert _compose(gains, -20.0, limits).stimulus_id == _compose(
        gains, -20.0, None,
    ).stimulus_id


def test_a_role_absent_from_the_limits_keeps_its_nominal_sweep():
    gains = {"woofer": -6.0, "tweeter": -46.0}
    nominal = _compose(gains, -20.0)
    partial = _compose(gains, -20.0, {"woofer": 4.0})
    assert _sweep_duration_s(partial, "sweep_w") < _sweep_duration_s(
        nominal, "sweep_w",
    )
    assert _sweep_duration_s(partial, "sweep_t") == _sweep_duration_s(
        nominal, "sweep_t",
    )


def test_a_limit_shorter_than_one_cycle_refuses_by_name():
    """An unmeasurable band is a refusal, not a shorter sweep."""
    with pytest.raises(ValueError, match=r"woofer MEASURE sweep over \[150,4000\] Hz"):
        _compose({"woofer": -6.0, "tweeter": -46.0}, -20.0, {"woofer": 0.001})


def test_the_kernel_refuses_a_ceiling_under_one_cycle_at_f1():
    with pytest.raises(ValueError):
        phase_closing_duration_s(150.0, 4000.0, at_or_below_s=0.001)


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_a_non_positive_or_non_finite_ceiling_refuses(bad):
    with pytest.raises(ValueError, match="at_or_below_s"):
        phase_closing_duration_s(150.0, 4000.0, at_or_below_s=bad)


def test_the_compose_path_discloses_only_when_the_fit_shortened_the_request(caplog):
    gains = {"woofer": -6.0, "tweeter": -46.0}
    with caplog.at_level(logging.INFO, logger="jasper.audio_measurement.stimulus.program"):
        _compose(gains, -20.0, {"woofer": 12.0, "tweeter": 12.0})
    assert event_records(caplog, "measure_program.sweep_fitted") == []

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="jasper.audio_measurement.stimulus.program"):
        _compose(gains, -20.0, {"woofer": 4.0, "tweeter": 4.0})
    # Only the woofer's fit acts: the tweeter's 3 s nominal clears 4 s.
    fields = event_fields(caplog, "measure_program.sweep_fitted")
    assert fields["role"] == "woofer"
    assert fields["limit_s"] == "4.0"
    assert fields["sweep_nominal_s"] == "4.005766"
    assert fields["sweep_fitted_s"] == "3.983876"


def test_driver_sweep_duration_is_longer_for_lf_and_bounded_for_tweeter() -> None:
    assert driver_sweep_duration_s("subwoofer") == 12.0
    assert driver_sweep_duration_s("woofer") == 12.0
    assert driver_sweep_duration_s("mid") == 8.0
    assert driver_sweep_duration_s("tweeter") == 4.0
    assert driver_sweep_duration_s("future_role") == 6.0
