# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import math

import numpy as np
import pytest

from jasper.active_speaker.graph.branch_chain import (
    CHAIN_GRID_HZ,
    _GRID_HF_TAIL_FROM_HZ,
    _GRID_HF_TAIL_STEP_HZ,
    CROSSOVER_EDGE_ATTENUATION_DB,
    branch_chain_peak,
    branch_chain_peak_db,
    branch_headroom_db,
    chain_response,
    RoleProtectionDisagrees,
    confirmed_protection_sections,
    crossover_response_complex,
    crossover_response_db,
    radiating_band_hz,
    camilla_evaluation_grid,
    camilla_filter_response,
    rear_stage_response,
)
from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.graph.emit.filters import BASELINE_LIMITER_CLIP_LIMIT_DB
from jasper.active_speaker.graph.transfer import complex_channel_transfer
from jasper.active_speaker.graph.rear_stage import MAX_ALLPASS_Q, compile_rear_stage, read_rear_calibration
from jasper.platform.biquad import (
    EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, HEADROOM_MARGIN_DB, PEAK_EPS_DB, RESPONSE_NYQUIST_HZ, RESPONSE_SAMPLE_RATE_HZ,
    SHELF_BIQUAD_TYPES, FilterSpec, filter_response_complex, headroom_charge_db,
)
from tests.active_speaker.graph.test_rear_output_foundation import _rear_document

# The woofer branch of a graph that a JTS3 speaker ran: LR4 at 2000 Hz. Its
# emitted headroom of -22.4581 dB is the sum of the positive gains.


def _peaking(freq: float, q: float, gain: float) -> dict[str, float | str]:
    return {"biquad_type": "Peaking", "freq": freq, "q": q, "gain": gain}


JTS3_20260728_WOOFER: tuple[dict[str, float | str], ...] = (
    _peaking(802.8634, 2.9666, -6.6614),
    _peaking(1122.9276, 2.2072, -4.3468),
    _peaking(1328.0267, 2.0000, -1.0859),
    _peaking(262.3864, 2.0000, -1.0447),
    _peaking(574.0260, 2.0000, -0.6195),
    _peaking(2747.3374, 8.0000, 11.6155),  # 750 Hz into its own stopband
    _peaking(2196.7060, 2.0518, 5.9619),  # also above Fc
    _peaking(377.3931, 2.9666, 4.8807),  # the only in-band boost
)
JTS3_20260728_WOOFER_SECTIONS = (
    CrossoverSection(fc_hz=2000.0, order=4, highpass=False),
)
JTS3_20260728_WOOFER_TRIM_DB = 0.0
JTS3_20260728_APPLIED_HEADROOM_DB = 22.4581


def test_linkwitz_riley_is_six_db_down_at_its_own_corner():
    """Each branch of an LR pair is half-power at Fc, so the two sum to unity."""
    for order in (2, 4, 8):
        for highpass in (False, True):
            at_fc = crossover_response_db(
                np.array([2000.0]),
                (CrossoverSection(2000.0, order, highpass=highpass),),
            )[0]
            assert at_fc == pytest.approx(-6.0206, abs=1e-3), (order, highpass)


def test_complex_response_is_the_single_source_for_magnitude():
    freqs = np.geomspace(200.0, 12_000.0, 300)
    sections = (
        CrossoverSection(500.0, 2, highpass=True),
        CrossoverSection(4000.0, 4, highpass=False),
    )
    response = crossover_response_complex(freqs, sections)
    assert np.any(np.abs(response.imag) > 1e-6)
    assert crossover_response_db(freqs, sections) == pytest.approx(
        20.0 * np.log10(np.maximum(np.abs(response), 1e-12)), abs=1e-12
    )


def test_confirmed_protection_sections_bind_exact_current_role_targets():
    profile = {"targets": [
        {
            "role": "tweeter", "target_fingerprint": "t",
            "required_protection_filters": [{
                "kind": "highpass", "cutoff_hz": 1800.0,
                "minimum_slope_db_per_octave": 24.0,
            }],
        },
        {
            "role": "woofer", "target_fingerprint": "w",
            "required_protection_filters": [{
                "kind": "lowpass", "cutoff_hz": 3000.0,
                "minimum_slope_db_per_octave": 18.0,
            }],
        },
    ]}
    sections = confirmed_protection_sections(
        profile, {"woofer": "w", "tweeter": "t"}
    )
    assert sections == {
        "tweeter": (CrossoverSection(1800.0, 4, True),),
        "woofer": (CrossoverSection(3000.0, 4, False),),
    }
    with pytest.raises(ValueError, match="not unique"):
        confirmed_protection_sections(profile, {"tweeter": "stale"})
    profile["targets"][0]["required_protection_filters"][0][
        "minimum_slope_db_per_octave"
    ] = 60.0
    with pytest.raises(ValueError, match="unsupported"):
        confirmed_protection_sections(profile, {"tweeter": "t"})
    with pytest.raises(ValueError, match="filters are missing"):
        confirmed_protection_sections(
            {"targets": [{"role": "tweeter", "target_fingerprint": "t"}]},
            {"tweeter": "t"},
        )


def test_two_outputs_of_one_role_may_not_confirm_different_protection():
    """The emitted role chain is ONE pipeline step over every output of the role:
    a union would apply the rear's high-pass to the front driver."""
    def _profile(rear_cutoff_hz):
        return {"targets": [
            {"role": "woofer", "target_fingerprint": "w",
             "required_protection_filters": [{
                 "kind": "highpass", "cutoff_hz": 40.0,
                 "minimum_slope_db_per_octave": 24.0}]},
            {"role": "woofer", "target_fingerprint": "r", "output_variant": "rear",
             "required_protection_filters": [{
                 "kind": "highpass", "cutoff_hz": rear_cutoff_hz,
                 "minimum_slope_db_per_octave": 24.0}]},
        ]}

    agreed = confirmed_protection_sections(_profile(40.0), {"woofer": "w", "woofer:rear": "r"})
    assert agreed == {"woofer": (CrossoverSection(40.0, 4, True),)}
    with pytest.raises(RoleProtectionDisagrees) as excinfo:
        confirmed_protection_sections(_profile(120.0), {"woofer": "w", "woofer:rear": "r"})
    assert (excinfo.value.code, excinfo.value.role) == ("role_protection_sections_disagree", "woofer")


def test_crossover_attenuation_reproduces_the_jts3_stopband_numbers():
    """The emitted LR4 lowpass takes 13.3 and 7.8 dB from the two stopband boosts (#1809)."""
    freqs = np.array([2747.3374, 2196.7060, 377.3931])
    attenuation = crossover_response_db(freqs, JTS3_20260728_WOOFER_SECTIONS)
    # A hundredth of a dB, because the model is the digital filter that the graph runs.
    assert attenuation[0] == pytest.approx(-13.32, abs=0.01)
    assert attenuation[1] == pytest.approx(-7.83, abs=0.01)
    assert attenuation[2] == pytest.approx(0.0, abs=0.05)


def test_a_crossover_section_never_passes_more_than_unity():
    """So a cut-only chain behind a crossover cannot reach unity and needs no evaluation."""
    for order in (2, 4, 8):
        for highpass in (False, True):
            response = crossover_response_db(
                CHAIN_GRID_HZ, (CrossoverSection(2000.0, order, highpass=highpass),)
            )
            assert float(np.max(response)) <= 1e-9


def test_radiating_band_is_the_three_db_span_and_mirrors_about_fc():
    lo_w, hi_w = radiating_band_hz(JTS3_20260728_WOOFER_SECTIONS)
    lo_t, hi_t = radiating_band_hz((CrossoverSection(2000.0, 4, highpass=True),))
    assert lo_w == 0.0 and hi_t == float("inf")
    assert hi_w == pytest.approx(1602.9, abs=0.5)
    assert lo_t == pytest.approx(2495.5, abs=0.5)
    # Mirrored about Fc in log frequency: neither driver gets more of the handoff.
    assert hi_w * lo_t == pytest.approx(2000.0 ** 2, rel=1e-6)
    # The tolerance is the analog-prototype-vs-digital-filter difference that the
    # band solve accepts; the CHARGE does not accept it.
    for band_hz, sections in (
        (hi_w, JTS3_20260728_WOOFER_SECTIONS),
        (lo_t, (CrossoverSection(2000.0, 4, highpass=True),)),
    ):
        assert crossover_response_db(
            np.array([band_hz]), sections
        )[0] == pytest.approx(-CROSSOVER_EDGE_ATTENUATION_DB, abs=0.05)


@pytest.mark.parametrize("fc_hz", [500.0, 2000.0, 5000.0, 10_000.0])
@pytest.mark.parametrize("order", [2, 4, 8])
@pytest.mark.parametrize("highpass", [False, True])
def test_the_band_edge_is_conservative_at_every_corner(fc_hz, order, highpass):
    """The band comes from the ANALOG prototype and the response is the digital
    filter, so the edge misses -3 dB by more as the corner rises: LR4 low-pass
    -2.98 dB at 2 kHz, -2.87 at 5 kHz, -2.43 at 10 kHz (high-pass -2.08)."""
    sections = (CrossoverSection(fc_hz, order, highpass=highpass),)
    lo_hz, hi_hz = radiating_band_hz(sections)
    edge_hz = lo_hz if highpass else hi_hz
    at_edge_db = float(crossover_response_db(np.array([edge_hz]), sections)[0])
    assert -CROSSOVER_EDGE_ATTENUATION_DB <= at_edge_db <= -1.5


def test_radiating_band_of_a_three_way_mid_is_bounded_on_both_sides():
    lo, hi = radiating_band_hz((
        CrossoverSection(400.0, 4, highpass=True),
        CrossoverSection(3000.0, 4, highpass=False),
    ))
    assert lo == pytest.approx(499.2, abs=0.5)
    assert hi == pytest.approx(2404.4, abs=0.5)


def test_a_mid_squeezed_between_two_crossovers_gets_an_empty_band():
    """It reaches full output nowhere, so it gets no lift band."""
    lo, hi = radiating_band_hz((
        CrossoverSection(400.0, 4, highpass=True),
        CrossoverSection(500.0, 4, highpass=False),
    ))
    assert lo > hi


def test_a_branch_with_no_crossover_radiates_everywhere():
    """A one-way box, and any caller with no topology to declare."""
    assert radiating_band_hz(()) == (0.0, float("inf"))


def test_radiating_band_refuses_a_zero_edge():
    with pytest.raises(ValueError, match="must be positive"):
        radiating_band_hz(JTS3_20260728_WOOFER_SECTIONS, edge_attenuation_db=0.0)


def test_the_jts3_profile_charged_five_times_its_realized_peak():
    """The #1808 keystone, on the applied woofer branch."""
    sum_of_positives = sum(
        float(f["gain"]) for f in JTS3_20260728_WOOFER if float(f["gain"]) > 0.0
    )
    assert sum_of_positives == pytest.approx(JTS3_20260728_APPLIED_HEADROOM_DB, abs=1e-3)

    peak_db = branch_chain_peak_db(
        JTS3_20260728_WOOFER,
        sections=JTS3_20260728_WOOFER_SECTIONS,
        trim_db=JTS3_20260728_WOOFER_TRIM_DB,
    )
    assert peak_db == pytest.approx(4.00, abs=0.005)
    charge = branch_headroom_db(
        JTS3_20260728_WOOFER,
        sections=JTS3_20260728_WOOFER_SECTIONS,
        trim_db=JTS3_20260728_WOOFER_TRIM_DB,
    )
    assert charge == pytest.approx(peak_db + HEADROOM_MARGIN_DB)
    assert JTS3_20260728_APPLIED_HEADROOM_DB - charge == pytest.approx(17.46, abs=0.05)


def test_the_realized_peak_sits_at_the_only_in_band_boost():
    """The chain peaks at 377 Hz, the one boost that the crossover does not attenuate."""
    magnitude_db = 20.0 * np.log10(
        np.abs(chain_response(JTS3_20260728_WOOFER, CHAIN_GRID_HZ))
    ) + crossover_response_db(CHAIN_GRID_HZ, JTS3_20260728_WOOFER_SECTIONS)
    assert float(CHAIN_GRID_HZ[int(np.argmax(magnitude_db))]) == pytest.approx(
        377.4, rel=0.02
    )


def test_the_crossover_term_is_what_makes_the_stopband_boosts_free():
    """With no crossover declared the charge is higher: the conservative fallback."""
    naked = branch_chain_peak_db(JTS3_20260728_WOOFER)
    behind_crossover = branch_chain_peak_db(
        JTS3_20260728_WOOFER, sections=JTS3_20260728_WOOFER_SECTIONS,
    )
    assert naked > behind_crossover
    # The two stopband bells overlap, so the cascade is higher than either bell alone.
    assert naked == pytest.approx(14.34, abs=0.1)


def test_the_trim_lowers_the_charge_exactly():
    """This is why ``normalize_shift_db`` is net-neutral in the flow."""
    peak = branch_chain_peak_db(
        JTS3_20260728_WOOFER, sections=JTS3_20260728_WOOFER_SECTIONS,
    )
    for trim_db in (-1.0, -2.478, -6.0):
        shifted = branch_chain_peak_db(
            JTS3_20260728_WOOFER,
            sections=JTS3_20260728_WOOFER_SECTIONS, trim_db=trim_db,
        )
        assert shifted == pytest.approx(peak + trim_db, abs=1e-9)


def test_a_common_trim_shift_is_net_neutral():
    def _system_level(trim_db: float) -> float:
        charge = branch_headroom_db(
            JTS3_20260728_WOOFER,
            sections=JTS3_20260728_WOOFER_SECTIONS, trim_db=trim_db,
        )
        return -charge + trim_db  # the pre-split gain plus the branch's own

    baseline = _system_level(0.0)
    for shift_db in (0.5, 2.478, 3.9):
        assert _system_level(-shift_db) == pytest.approx(baseline, abs=1e-9)
    # NOT neutral once the chain is below unity: the charge floors at 0.
    assert _system_level(-8.0) < baseline


def test_a_cut_only_chain_costs_nothing_and_needs_no_evaluation():
    """With no positive gain the peak is known, so no grid is evaluated."""
    cuts = tuple(f for f in JTS3_20260728_WOOFER if float(f["gain"]) < 0.0)
    assert branch_chain_peak_db(cuts, sections=JTS3_20260728_WOOFER_SECTIONS) == 0.0
    assert branch_headroom_db(cuts, sections=JTS3_20260728_WOOFER_SECTIONS) == 0.0
    # A trimmed cut-only branch reports its trim, not a false 0.
    assert branch_chain_peak_db(cuts, trim_db=-3.0) == -3.0
    assert branch_headroom_db((), trim_db=-3.0) == 0.0


def test_the_short_circuit_agrees_with_the_evaluator_it_skips():
    cuts = tuple(f for f in JTS3_20260728_WOOFER if float(f["gain"]) < 0.0)
    evaluated = float(np.max(
        20.0 * np.log10(np.abs(chain_response(cuts, CHAIN_GRID_HZ)))
        + crossover_response_db(CHAIN_GRID_HZ, JTS3_20260728_WOOFER_SECTIONS)
    ))
    assert evaluated <= 0.0


def test_a_chain_that_cannot_clip_is_charged_nothing():
    buried = (_peaking(2747.3374, 8.0, 6.0),)
    assert branch_chain_peak_db(
        buried, sections=JTS3_20260728_WOOFER_SECTIONS
    ) == pytest.approx(0.0, abs=0.001)
    assert branch_headroom_db(buried, sections=JTS3_20260728_WOOFER_SECTIONS) == 0.0


def test_overlapping_boosts_at_one_frequency_still_add():
    """Two coincident +3 dB bells charge as +6 dB, not as +3."""
    stacked = (_peaking(800.0, 2.0, 3.0), _peaking(800.0, 2.0, 3.0))
    assert branch_chain_peak_db(stacked) == pytest.approx(6.0, abs=0.05)


def test_the_margin_lands_the_loudest_bin_on_the_limiter_threshold():
    """The per-driver limiters sit at -1.0 dBFS, so the loudest bin of a fully
    charged correction arrives at the backstop, not into it."""
    assert HEADROOM_MARGIN_DB == pytest.approx(-BASELINE_LIMITER_CLIP_LIMIT_DB)


@pytest.mark.parametrize("peak_db", [-12.0, -0.5, 0.0])
def test_no_charge_below_unity(peak_db):
    assert headroom_charge_db(peak_db) == 0.0


def test_charge_above_unity_is_peak_plus_margin():
    assert headroom_charge_db(4.0) == pytest.approx(4.0 + HEADROOM_MARGIN_DB)


def test_the_grid_spans_the_whole_domain_the_peak_is_taken_over():
    """Wider than the fit's 150 Hz-floored grid: the runtime contract reads a
    graph it does not trust, and must see a boost at 60 Hz."""
    assert float(CHAIN_GRID_HZ[0]) == pytest.approx(EVALUABLE_HZ_MIN)
    assert float(CHAIN_GRID_HZ[-1]) == pytest.approx(EVALUABLE_HZ_MAX)
    assert branch_chain_peak_db(
        (_peaking(60.0, 2.0, 5.0),)
    ) == pytest.approx(5.0, abs=0.05)


def test_the_background_resolution_is_never_coarser_than_it_was():
    grid = np.asarray(CHAIN_GRID_HZ)
    assert float(np.max(np.diff(np.log2(grid)))) <= 1.0 / 48.0 + 1e-4

    tail = grid[grid >= _GRID_HF_TAIL_FROM_HZ]
    assert float(np.max(np.diff(tail))) <= _GRID_HF_TAIL_STEP_HZ + 1e-6
    # Below the corner the spacing is exactly 1/48 octave.
    head = np.log2(grid[grid < _GRID_HF_TAIL_FROM_HZ])
    assert float(np.min(np.diff(head))) == pytest.approx(1.0 / 48.0, abs=1e-4)


@pytest.mark.parametrize(
    ("filters", "sections", "sweep_hz", "was_read_db"),
    [
        pytest.param(
            (_peaking(20_000.0, 0.5, 3.0),) * 5 + (_peaking(18_182.0, 1.0, -8.0),) * 3,
            (CrossoverSection(1600.0, 4, highpass=True),),
            (15_000.0, EVALUABLE_HZ_MAX),
            0.8596,
            id="ultrasonic",
        ),
        pytest.param(
            (_peaking(20.0, 0.5, 3.0),) * 5 + (_peaking(22.0, 1.0, -8.0),) * 3,
            (CrossoverSection(1600.0, 4, highpass=False),),
            (EVALUABLE_HZ_MIN, 60.0),
            1.4733,
            id="subsonic",
        ),
    ],
)
def test_a_cascade_peaking_outside_the_audio_band_is_charged_for_it(
    filters, sections, sweep_hz, was_read_db,
):
    """#2758: the peak of a MIXED-SIGN cascade can sit outside the hull of its
    own centres and outside the audio band."""
    dense = np.geomspace(*sweep_hz, 400_000)
    true_peak_db = float(np.max(
        20.0 * np.log10(np.abs(chain_response(filters, dense)))
        + crossover_response_db(dense, sections)
    ))
    read_db = branch_chain_peak_db(filters, sections=sections)

    assert read_db > was_read_db + 1.0, "the grid still has the hole"
    assert true_peak_db - read_db < 0.07
    assert branch_headroom_db(filters, sections=sections) > true_peak_db


def test_a_filter_centred_in_the_nyquist_sliver_is_read_at_its_full_gain():
    """A filter can sit in the 4.8 Hz between ``EVALUABLE_HZ_MAX`` and Nyquist,
    above the top of the background grid."""
    sliver = (_peaking(23_999.0, 8.0, 12.0),)

    assert EVALUABLE_HZ_MAX < 23_999.0 < 0.5 * RESPONSE_SAMPLE_RATE_HZ
    assert branch_chain_peak_db(sliver) == pytest.approx(12.0, abs=1e-6)
    # Premise: the edge sample alone under-reads.
    assert float(np.max(20.0 * np.log10(np.abs(
        chain_response(sliver, np.asarray([EVALUABLE_HZ_MAX]))
    )))) < 0.05


def test_a_centre_above_nyquist_is_read_by_the_background_it_mirrors_into():
    """The other side of the same boundary: the rule above is not "clamp everything"."""
    above = (_peaking(30_000.0, 8.0, 12.0),)
    assert branch_chain_peak_db(above) == pytest.approx(12.0, abs=0.11)


@pytest.mark.parametrize("shape", ["Peaking", "Lowshelf", "Highshelf", "Notch", "Highpass", "Lowpass"])
def test_both_chain_evaluators_read_what_the_scalar_evaluator_reads(shape):
    """The grid ends on Nyquist, where some filters centred on it read 0/0."""
    rng = np.random.default_rng(0)
    freqs = np.append(np.geomspace(EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX, 200), RESPONSE_NYQUIST_HZ)
    for freq in [*10.0 ** rng.uniform(0.0, 4.3, 25), RESPONSE_NYQUIST_HZ]:
        gain, q = rng.uniform(-40.0, 20.0), 10.0 ** rng.uniform(-1.0, 3.0)
        defined = {"type": "Biquad", "parameters": {"type": shape, "freq": freq, "gain": gain, "q": q}}
        record = {"biquad_type": shape, "freq": freq, "gain": gain, "q": q}
        for response, width in (
            (camilla_filter_response([defined], freqs), q),
            (chain_response([record], freqs), None if shape in SHELF_BIQUAD_TYPES else q),
        ):
            expected = filter_response_complex(FilterSpec("scalar", shape, freq, gain, width), freqs)
            np.testing.assert_allclose(response, expected, rtol=1e-10, atol=1e-12, err_msg=f"{freq} Hz")


def test_the_peak_accessor_names_where_the_chain_peaks():
    """A refusal is not actionable without the frequency."""
    peak_db, peak_hz = branch_chain_peak(_ULTRASONIC_CASCADE, sections=_HP_1600)

    assert peak_db == pytest.approx(branch_chain_peak_db(
        _ULTRASONIC_CASCADE, sections=_HP_1600,
    ))
    assert peak_hz == pytest.approx(21_500.0, abs=200.0)
    # The cut-only path evaluates no grid: nan, because 0.0 would read as DC.
    assert math.isnan(branch_chain_peak((_peaking(1000.0, 2.0, -3.0),))[1])


_HP_1600 = (CrossoverSection(1600.0, 4, highpass=True),)
_ULTRASONIC_CASCADE = (
    (_peaking(20_000.0, 0.5, 3.0),) * 5 + (_peaking(18_182.0, 1.0, -8.0),) * 3
)
_SUBSONIC_CASCADE = (
    (_peaking(20.0, 0.5, 3.0),) * 5 + (_peaking(22.0, 1.0, -8.0),) * 3
)

#: Where `HEADROOM_MARGIN_DB` stops covering the grid's sampling residue, Hz.
#: The residue is <=0.18 dB from 14 to 22 kHz. Above that it exceeds the margin
#: (1.04 dB at the fit engine's rails near 23.5 kHz, 3.77 dB with unbounded Q),
#: and the -1.0 dB per-driver limiters are the backstop (#2850). The number
#: belongs to `branch_chain`'s note on `HEADROOM_MARGIN_DB`.
_HEADROOM_UNDER_READ_FLOOR_HZ = 22_000.0


def _background_only_read_db(filters) -> float:
    """The grid read WITHOUT this module's shape-aware samples."""
    centres = sorted(
        freq for entry in filters
        if 0.0 < (freq := float(entry["freq"])) < 0.5 * RESPONSE_SAMPLE_RATE_HZ
    )
    extra = [EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX, *centres]
    extra.extend(math.sqrt(a * b) for a, b in zip(centres, centres[1:]))
    grid = np.unique(np.concatenate([
        np.geomspace(
            EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX,
            round(48 * math.log2(EVALUABLE_HZ_MAX / EVALUABLE_HZ_MIN)) + 1,
        ),
        np.asarray(extra, dtype=np.float64),
    ]))
    return float(np.max(
        20.0 * np.log10(np.maximum(np.abs(chain_response(filters, grid)), 1e-12))
    ))


@pytest.mark.parametrize(
    "biquad_type,corner_hz,gain_db",
    [
        ("Lowshelf", 1.8, 12.0),
        ("Lowshelf", 1.0, 12.0),
        ("Lowshelf", 0.5, 12.0),
        # At Nyquist the gap is a fixed 6.5 % of the shelf gain, so this row needs a
        # taller shelf to clear the margin. `_validated_biquad_entry` accepts any
        # positive ``freq`` below Nyquist, so a tampered graph can carry one.
        ("Highshelf", 23_990.0, 20.0),
    ],
)
def test_a_shelf_is_charged_at_its_asymptote_not_at_the_domain_edge(
    biquad_type, corner_hz, gain_db,
):
    """#2846: a shelf's extreme is its ASYMPTOTE, which sits PAST its corner."""
    filters = [{
        "biquad_type": biquad_type, "freq": corner_hz, "q": 0.7071, "gain": gain_db,
    }]

    under_read = gain_db - _background_only_read_db(filters)
    assert under_read > HEADROOM_MARGIN_DB, (
        "premise: this shelf is a case the pre-fix grid under-read PAST the "
        "margin — if it were not, the pin below proves nothing"
    )
    assert branch_chain_peak_db(filters) == pytest.approx(gain_db, abs=PEAK_EPS_DB)


def test_the_ultrasonic_mixed_sign_residue_sits_under_the_headroom_margin():
    filters = [
        {"biquad_type": "Peaking", "freq": 23_632.6, "q": 3.67, "gain": 10.01},
        {"biquad_type": "Peaking", "freq": 23_648.1, "q": 5.58, "gain": -9.53},
    ]
    dense = np.linspace(23_000.0, 0.5 * RESPONSE_SAMPLE_RATE_HZ, 200_001)
    truth_db = float(np.max(
        20.0 * np.log10(np.abs(chain_response(filters, dense)))
    ))

    assert truth_db - _background_only_read_db(filters) > HEADROOM_MARGIN_DB, (
        "premise: the pre-fix grid under-read this pair by MORE than the margin"
    )
    assert truth_db - branch_chain_peak_db(filters) < HEADROOM_MARGIN_DB


def test_the_shared_grid_only_ever_reads_a_chain_higher():
    """The shape-aware samples add to the grid; they remove none."""
    corpus = (
        list(JTS3_20260728_WOOFER),
        [{"biquad_type": "Lowshelf", "freq": 1.8, "q": 0.7071, "gain": 12.0}],
        [
            {"biquad_type": "Peaking", "freq": 23_632.6, "q": 3.67, "gain": 10.01},
            {"biquad_type": "Peaking", "freq": 23_648.1, "q": 5.58, "gain": -9.53},
        ],
    )
    for filters in corpus:
        assert branch_chain_peak_db(filters) >= _background_only_read_db(filters)


def test_the_classifier_cannot_vouch_into_the_under_read_band():
    """The one thing that keeps the honest loop out of the open under-read band
    from about 22 kHz to Nyquist."""
    from jasper.active_speaker.diagnosis.features.classify import TRUSTED_CEILING_HZ
    from jasper.active_speaker.diagnosis.features.compose import classifiable_band_hz

    # The floor does not matter here; any value does.
    classifiable_hi_hz = classifiable_band_hz((100.0, TRUSTED_CEILING_HZ))[1]
    # One smoothing width, a sixth of an octave: a filter aimed at the top feature can sit this far above it.
    highest_vouchable_hz = classifiable_hi_hz * 2 ** (1 / 6)

    # First, so that a ceiling change fails with the message that says what to do.
    assert highest_vouchable_hz < _HEADROOM_UNDER_READ_FLOOR_HZ, (
        f"the classifier can now vouch up to {highest_vouchable_hz:.1f} Hz, "
        f"into the >= {_HEADROOM_UNDER_READ_FLOOR_HZ:.0f} Hz band where the "
        "sampling residue exceeds HEADROOM_MARGIN_DB. The #2850 tail closed "
        "14-22 kHz to <=0.18 dB residue but left ~22 kHz-Nyquist open (1.04 "
        "dB at fit-engine rails, 3.77 dB with unbounded Q), where the -1.0 "
        "dB per-driver limiters remain the only backstop. The "
        "producer-side protection that made R8's widened boost caps safe to "
        "land with that band open has just been removed -- lower "
        "TRUSTED_CEILING_HZ back down, or close the "
        "~22 kHz-Nyquist residue"
    )
    assert classifiable_hi_hz == pytest.approx(12_699.2084, abs=1e-3)
    assert highest_vouchable_hz == pytest.approx(14_254.3795, abs=1e-3)


def test_a_rails_legal_pair_near_nyquist_still_under_reads_past_the_margin():
    """The open #2850 band itself."""
    filters = [
        {"biquad_type": "Peaking", "freq": 23_549.9982, "q": 6.8434, "gain": 11.3035},
        {"biquad_type": "Peaking", "freq": 23_531.7808, "q": 8.0, "gain": -11.8646},
    ]
    dense = np.linspace(23_000.0, 0.5 * RESPONSE_SAMPLE_RATE_HZ, 200_001)
    truth_db = float(np.max(
        20.0 * np.log10(np.abs(chain_response(filters, dense)))
    ))

    assert truth_db - branch_chain_peak_db(filters) > HEADROOM_MARGIN_DB - 0.05, (
        "premise: a fit-rails-legal pair near Nyquist under-reads by more "
        "than the margin -- if the grid closes this, delete this pin and "
        "the classifier tripwire above together"
    )


@pytest.mark.parametrize(
    ("filters", "sweep_hz"),
    [
        pytest.param(_ULTRASONIC_CASCADE, (15_000.0, EVALUABLE_HZ_MAX), id="ultrasonic"),
        pytest.param(_SUBSONIC_CASCADE, (EVALUABLE_HZ_MIN, 60.0), id="subsonic"),
    ],
)
def test_a_cascade_that_peaks_outside_the_audible_band_is_charged_in_full(
    filters, sweep_hz,
):
    sections = _HP_1600 if sweep_hz[0] > 100.0 else (
        CrossoverSection(1600.0, 4, highpass=False),
    )
    dense = np.geomspace(*sweep_hz, 200_000)
    truth_db = float(np.max(
        20.0 * np.log10(np.abs(chain_response(filters, dense)))
        + crossover_response_db(dense, sections)
    ))

    charge_db = branch_headroom_db(filters, sections=sections)
    assert truth_db < charge_db < truth_db + HEADROOM_MARGIN_DB


def _between_grid_bins_hz() -> float:
    """The worst place to hide a narrow filter: midway between two ADJACENT bins near 1 kHz."""
    grid = np.asarray(CHAIN_GRID_HZ)
    index = int(np.searchsorted(grid, 1000.0))
    return float(math.sqrt(grid[index - 1] * grid[index]))


@pytest.mark.parametrize("q", [0.5, 8.0, 50.0, 500.0, 2000.0, 20000.0])
def test_a_boost_is_read_at_its_full_gain_at_any_q(q):
    """Tamper hardening: a fixed log grid is blind to anything narrower than its
    spacing, so a +12 dB Q 2000 filter between two bins would read 0 dB."""
    assert branch_chain_peak_db(
        (_peaking(_between_grid_bins_hz(), q, 12.0),)
    ) == pytest.approx(12.0, abs=1e-6)


@pytest.mark.parametrize(
    ("biquad_type", "freq"), [("Lowshelf", 30.0), ("Highshelf", 18_000.0)],
)
def test_a_shelf_is_read_at_its_full_gain_past_the_band_edges(biquad_type, freq):
    """A shelf's extreme is past its corner: a +12 dB Lowshelf at 30 Hz has
    reached only 9.69 dB by 20 Hz."""
    assert branch_chain_peak_db(
        ({"biquad_type": biquad_type, "freq": freq, "q": 0.7071, "gain": 12.0},)
    ) == pytest.approx(12.0, abs=0.01)


@pytest.mark.parametrize("q", [0.5, 8.0, 30.0, 200.0])
@pytest.mark.parametrize("separation", [1.001, 1.01, 1.06, 1.25])
def test_a_cascade_peak_between_two_centres_is_not_missed(q, separation):
    """Two near-coincident bells reach more TOGETHER in the middle than either
    does at the other's centre."""
    filters = (
        _peaking(1000.0, q, 6.0),
        _peaking(1000.0 * separation, q, 6.0),
    )
    dense = np.geomspace(1000.0 * 0.8, 1000.0 * separation * 1.25, 40_000)
    true_peak = float(np.max(
        20.0 * np.log10(np.abs(chain_response(filters, dense)))
    ))
    assert branch_chain_peak_db(filters) > true_peak - 0.1


def test_the_honest_emitters_worst_case_was_already_inside_the_margin():
    """At the fit engine's own Q ceiling the grid error stays inside the margin."""
    from jasper.active_speaker.drivers.fit import PEAKING_Q_MAX

    filters = (_peaking(_between_grid_bins_hz(), PEAKING_Q_MAX, 12.0),)
    on_the_fixed_grid = float(np.max(20.0 * np.log10(
        np.abs(chain_response(filters, CHAIN_GRID_HZ))
    )))
    assert 12.0 - on_the_fixed_grid < HEADROOM_MARGIN_DB


@pytest.mark.parametrize("order", [2, 4, 8])
@pytest.mark.parametrize("fc_hz", [200.0, 2000.0, 6000.0, 10_000.0])
def test_a_linkwitz_riley_pair_sums_to_unity_at_every_frequency(order, fc_hz):
    freqs = np.geomspace(20.0, 20_000.0, 1000)
    low = crossover_response_db(
        freqs, (CrossoverSection(fc_hz, order, highpass=False),)
    )
    high = crossover_response_db(
        freqs, (CrossoverSection(fc_hz, order, highpass=True),)
    )
    summed_db = 20.0 * np.log10(np.abs(10.0 ** (low / 20.0) + 10.0 ** (high / 20.0)))
    assert float(np.max(np.abs(summed_db))) < 0.01
    assert float(np.max(low)) <= 1e-9 and float(np.max(high)) <= 1e-9


@pytest.mark.parametrize("order", [4, 8])
@pytest.mark.parametrize("highpass", [False, True])
def test_the_model_is_the_butterworth_biquad_cascade_the_graph_realizes(
    order, highpass,
):
    """LR(N) is two cascaded Butterworth passes of order N/2, checked against the
    SHARED evaluator."""
    fc_hz, butterworth_order = 2000.0, order // 2
    qs = [
        1.0 / (2.0 * math.sin(math.pi * (2 * k + 1) / (2 * butterworth_order)))
        for k in range(butterworth_order // 2)
    ]
    expected_sections = [
        {"biquad_type": "Highpass" if highpass else "Lowpass",
         "freq": fc_hz, "q": q, "gain": 0.0}
        for q in qs for _ in range(2)  # the Butterworth pass, run twice
    ]
    freqs = np.geomspace(20.0, 20_000.0, 400)
    expected_db = 20.0 * np.log10(np.abs(chain_response(expected_sections, freqs)))
    actual_db = crossover_response_db(
        freqs, (CrossoverSection(fc_hz, order, highpass=highpass),)
    )
    assert float(np.max(np.abs(actual_db - expected_db))) < 1e-9


def _chain(**overrides) -> dict:
    return {"gain_db": 0.0, "inverted": False, "delay_ms": 0.0, "muted": False,
            "filters": [], **overrides}


def _biquad(kind: str, **parameters) -> dict:
    return {"type": "Biquad", "parameters": {"type": kind, **parameters}}


def _combo(kind: str, freq: float, order: int) -> dict:
    return {"type": "BiquadCombo", "parameters": {"type": kind, "freq": freq, "order": order}}


def _branches(bass: dict | None = None, cancellation: dict | None = None, **document) -> dict:
    return _rear_document(rear={"bass": bass or _chain(), "cancellation": cancellation or _chain()}, **document)


_ALLPASS_GRID = [[{"freq": freq, "q": q} for freq, q in sections] for sections in (
    [], [(100.0, 0.7071)], [(100.0, 0.7071), (338.0, 0.7071)], [(30.0, 0.5), (90.0, 2.0), (400.0, MAX_ALLPASS_Q), (3000.0, 0.1)],
)]


@pytest.mark.parametrize("sections", _ALLPASS_GRID)
def test_the_direct_path_cannot_change_level(sections):
    _, direct = rear_stage_response(_rear_document(direct_allpass=sections), CHAIN_GRID_HZ)
    assert np.abs(direct) == pytest.approx(np.ones(CHAIN_GRID_HZ.shape), abs=1e-9)


_STAGE_DOCUMENTS = {
    "seed": _rear_document(),
    "seed_with_allpass": _rear_document(direct_allpass=_ALLPASS_GRID[2]),
    "muted_rear": _rear_document(rear_muted=True, direct_allpass=_ALLPASS_GRID[1]),
    "jts3_like": _branches(
        bass=_chain(delay_ms=0.5, filters=[_combo("ButterworthLowpass", 58.41, 3)]),
        cancellation=_chain(gain_db=-1.35, inverted=True, delay_ms=2.4375, filters=[
            _combo("ButterworthHighpass", 73.81, 4), _combo("ButterworthLowpass", 343.61, 8),
            _biquad("Allpass", freq=85.53, q=0.616), _biquad("Peaking", freq=190.0, q=0.996, gain=6.0),
        ]),
        direct_allpass=_ALLPASS_GRID[3],
    ),
}


@pytest.mark.parametrize("name", sorted(_STAGE_DOCUMENTS))
def test_the_compiled_stage_plays_what_the_evaluator_says(name):
    """The front woofer and the tweeter carry the direct path, the rear woofer the branch sum."""
    document = read_rear_calibration(_STAGE_DOCUMENTS[name], sample_rate=RESPONSE_SAMPLE_RATE_HZ)
    stage = compile_rear_stage(document, front_channel=0, rear_channel=2, tweeter_channel=1, channel_count=3)
    graph = {"devices": {"samplerate": RESPONSE_SAMPLE_RATE_HZ, "capture": {"channels": 3},
                         "playback": {"channels": 3}}, **stage}
    freqs = np.geomspace(20.0, 20000.0, 512)
    walked = complex_channel_transfer(graph, freqs, input_weights={0: 1, 1: 1, 2: 1},
                                      output_channels={"front": 0, "tweeter": 1, "rear": 2})
    rear, direct = rear_stage_response(document, freqs)
    # The walker quantises a delay to whole samples; every delay here is a whole sample at 48 kHz.
    for key, expected in (("front", direct), ("tweeter", direct), ("rear", rear)):
        assert walked[key] == pytest.approx(expected, abs=1e-9)


def test_a_narrow_allpass_peak_cannot_hide_between_grid_points():
    """At the q ceiling an all-pass makes a summed peak so narrow that a
    background grid alone misses it."""
    document = _branches(cancellation=_chain(inverted=True, filters=[_biquad("Allpass", freq=200.0, q=MAX_ALLPASS_Q)]))
    dense = np.geomspace(1.0, 23995.2, 400_000)
    truth = 20.0 * np.log10(np.max(np.abs(rear_stage_response(document, dense)[0])))
    grid = camilla_evaluation_grid(document["rear"]["cancellation"]["filters"])
    assert truth > 5.0
    assert 20.0 * np.log10(np.max(np.abs(rear_stage_response(document, grid)[0]))) == pytest.approx(truth, abs=0.05)
