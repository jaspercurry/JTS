"""Incident replay: the alignment that committed a commanded null (issue #2598).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from jasper.active_speaker.branch_chain import crossover_response_complex
from jasper.active_speaker.crossover_section import sections_by_role
from jasper.audio_measurement.comparison_bands import overlap_band_hz
from jasper.audio_measurement.program_analysis import ALIGNMENT_OK
from jasper.audio_measurement.program_analysis.model import (
    ALIGNMENT_ESTIMATED_FLAT_SUM,
    ALIGNMENT_FLAT_MINIMUM_EPSILON_DB,
    AlignmentEstimate,
)
from jasper.audio_measurement.program_analysis.dispatch import _build_candidate
from jasper.audio_measurement.program_analysis.response import (
    _ripple_db,
    _select_alignment_pair,
    predicted_branch_sum,
    summed_model_residual_delay_us,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "crossover_v2_alignment_incident_20260816"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


SESSION_CONTEXT = _fixture("session_context")
MEASURE_ALIGNMENT = _fixture("measure_alignment")
VERIFY_CURVES = _fixture("verify_curves")

REGION = SESSION_CONTEXT["crossover_region"]
APPLIED = MEASURE_ALIGNMENT["applied_candidate"]
FC_HZ = REGION["fc_hz"]
#: The pair the box committed: correlation's polarity at correlation's delay.
SEED_POLARITY_SIGN = -1 if APPLIED["polarity"] == "inverted" else 1
SEED_DELAY_US = APPLIED["delay_us"]
ANCHOR_DELAY_US = APPLIED["anchor_delay_us"]
TRIM_W_DB = APPLIED["trim_band_average_db"]["woofer"]
TRIM_T_DB = APPLIED["trim_band_average_db"]["tweeter"]
#: What the BOX computed for the pair it actually shipped, in the frame it
#: shipped it. Both numbers are the pre-#2598 candidate's own semantics:
#: ``alignment_seed_ripple_db`` was the summed ripple AT THE ANCHOR (zero
#: residual) and ``flatness_improvement_db`` was ``anchor − selected``, so the
#: difference is the ripple at the committed +96 us delay. Deriving it rather
#: than reading ``predicted_ripple_db`` is the whole point: that field is the
#: ZERO-RESIDUAL number, and comparing a model carrying +34.1 us of residual
#: against it compares two different quantities (#2607 review C2).
BOX_COMMITTED_RIPPLE_DB = (
    APPLIED["alignment_seed_ripple_db"] - APPLIED["flatness_improvement_db"]
)
#: How far an IDEAL filter model may sit from this speaker's measured branches
#: at the same pair and the same frame, before the substitution stops being
#: credible. Deliberately loose: the model is two textbook Linkwitz-Riley
#: sections and the box measured two real drivers in a real room, so the two
#: are expected to differ by dB, not by hundredths. What the fixture rests on
#: is the SCALE of the finding — both say this pair leaves more than 10 dB of
#: ripple where the declared polarity leaves under 1 — not on agreement to any
#: precision.
MODEL_VS_BOX_TOLERANCE_DB = 5.0
#: Declared |delay| search bound, margin-expanded exactly as
#: ``crossover_v2_flow.alignment_delay_search_bounds_us`` does (0.1 ms).
DELAY_BOUNDS_US = (
    max(0.0, REGION["delay_range_ms"][0] - 0.1) * 1000.0,
    (REGION["delay_range_ms"][1] + 0.1) * 1000.0,
)
SR = 48_000


def _declared_branches(n_bins: int = 8193, f_max_hz: float = 24_000.0):
    """``(freqs, W, T)`` for the preset's DECLARED crossover at the banked corner.
    """
    region = SimpleNamespace(
        fc_hz=REGION["fc_hz"],
        order=REGION["order"],
        lower_driver=REGION["lower_driver"],
        upper_driver=REGION["upper_driver"],
    )
    sections = sections_by_role([region])
    freqs = np.linspace(0.0, f_max_hz, n_bins)
    woofer = crossover_response_complex(freqs, sections=sections["woofer"])
    tweeter = crossover_response_complex(
        freqs, sections=sections["tweeter"],
    ) * 10.0 ** (-TRIM_T_DB / 20.0)
    return freqs, woofer, tweeter


def _summed_db(freqs, W, T, sign, delay_us, band):
    summed = predicted_branch_sum(
        W[band], T[band], TRIM_W_DB, TRIM_T_DB, sign,
        freqs_hz=freqs[band],
        residual_delay_us=summed_model_residual_delay_us(ANCHOR_DELAY_US, delay_us),
    )
    return summed, 20.0 * np.log10(np.maximum(np.abs(summed), 1e-12))


def test_the_fixture_is_the_incident_as_banked():
    """Identity guard. If any of these move, the fixture is a different event
    and every number below is about something else.
    """
    for name in ("session_context", "measure_alignment", "verify_curves"):
        prov = _fixture(name)["_provenance"]
        assert prov["issue"] == 2598
        assert prov["candidate_fingerprint"] == (
            "85a83ace1eaefb92838161f3f0676752937764a19f316334dc3827c1fff36375"
        )
        assert prov["sources"], "a fixture with no cited source is not evidence"

    # The declared design: a 4th-order Linkwitz-Riley pair, BOTH drivers
    # non-inverted. This is the target VERIFY grades against.
    assert REGION["target_type"] == "LinkwitzRiley"
    assert REGION["order"] == 4
    assert REGION["lower_polarity"] == "non-inverted"
    assert REGION["upper_polarity"] == "non-inverted"
    assert FC_HZ == pytest.approx(1648.7)

    # What shipped instead.
    assert APPLIED["polarity"] == "inverted"
    assert APPLIED["delay_us"] == pytest.approx(95.997, abs=1e-3)
    # Correlation's own seed was 388 us away from the delay that shipped, and on
    # the far side of zero — the sign this pair rested on was read at a lag the
    # candidate itself did not believe.
    assert APPLIED["alignment_seed_delay_us"] == pytest.approx(-291.996, abs=1e-3)
    assert APPLIED["delay_us"] - APPLIED["alignment_seed_delay_us"] > 380.0

    # And the branch that sign was read from was not measurable.
    assert SESSION_CONTEXT["capture_snr"]["tweeter"]["verdict"] == "insufficient"
    assert SESSION_CONTEXT["capture_snr"]["tweeter"]["snr_db"] < 0.0
    assert SESSION_CONTEXT["capture_snr"]["woofer"]["verdict"] == "ok"
    # Deterministic, not a one-off: a second MEASURE capture in the same
    # session, same answer.
    assert MEASURE_ALIGNMENT["one_more_round"]["polarity"] == "inverted"
    assert MEASURE_ALIGNMENT["one_more_round"]["alignment_status"] == ALIGNMENT_OK

    # The round ended honestly but empty-handed, which is the cost being paid.
    assert VERIFY_CURVES["adoption"]["outcome"] == "keep_for_iteration"
    assert VERIFY_CURVES["adoption"]["reason"] == "benefit_unproven"


def test_the_declared_design_model_reproduces_the_incident_at_scale():
    """The substitution this module rests on, stated at the precision it has.
    """
    freqs, W, T = _declared_branches()
    lo, hi = SESSION_CONTEXT["crossover_region_hz"]
    band = (freqs >= lo) & (freqs <= hi)
    shipped, _db = _summed_db(freqs, W, T, SEED_POLARITY_SIGN, SEED_DELAY_US, band)
    kept, _kept_db = _summed_db(freqs, W, T, +1, SEED_DELAY_US, band)
    modelled = _ripple_db(freqs[band], shipped, lo, hi)

    # Same pair, same delay, same band: the model and the box agree on scale.
    assert modelled > 10.0
    assert BOX_COMMITTED_RIPPLE_DB > 10.0
    assert abs(modelled - BOX_COMMITTED_RIPPLE_DB) < MODEL_VS_BOX_TOLERANCE_DB
    # And the gap that matters dwarfs the disagreement: the declared polarity
    # at the same delay is more than 9 dB flatter than either number above, so
    # no plausible model-vs-speaker error reverses the finding.
    assert _ripple_db(freqs[band], kept, lo, hi) < 1.0
    assert min(modelled, BOX_COMMITTED_RIPPLE_DB) - 1.0 > 9.0
    # The crossover region the box graded IS the nominal Fc-octave band, so the
    # fixture's banked span and the shipped derivation agree.
    assert (lo, hi) == pytest.approx(overlap_band_hz(FC_HZ))


def test_the_committed_pair_is_a_commanded_null():
    """The defect, in one comparison: same branches, same delay, one sign.
    """
    freqs, W, T = _declared_branches()
    lo, hi = SESSION_CONTEXT["crossover_region_hz"]
    band = (freqs >= lo) & (freqs <= hi)

    shipped, shipped_db = _summed_db(freqs, W, T, SEED_POLARITY_SIGN, SEED_DELAY_US, band)
    kept, _kept_db = _summed_db(freqs, W, T, +1, SEED_DELAY_US, band)

    null_hz = float(freqs[band][int(np.argmin(shipped_db))])
    assert shipped_db.min() < -12.0
    # The null sits in the blend, within a half-octave of the corner it was
    # ordered at — that is what makes it the crossover's and not the room's.
    assert FC_HZ / 1.5 <= null_hz <= FC_HZ * 1.5
    assert _ripple_db(freqs[band], shipped, lo, hi) > 10.0
    assert _ripple_db(freqs[band], kept, lo, hi) < 1.0


def test_the_flat_sum_selector_rejects_the_commanded_null():
    """The fix. Given the incident's own seed, the joint objective commits the
    declared polarity and says out loud that correlation lost.
    """
    freqs, W, T = _declared_branches()
    lo, hi = SESSION_CONTEXT["crossover_region_hz"]

    selection = _select_alignment_pair(
        freqs, W, T,
        fc_hz=FC_HZ, lo_hz=lo, hi_hz=hi,
        trim_w_db=TRIM_W_DB, trim_t_db=TRIM_T_DB,
        anchor_delay_us=ANCHOR_DELAY_US,
        seed_delay_us=SEED_DELAY_US,
        seed_polarity_sign=SEED_POLARITY_SIGN,
        delay_bounds_us=DELAY_BOUNDS_US,
    )
    assert selection is not None
    assert selection.objective == ALIGNMENT_ESTIMATED_FLAT_SUM
    assert selection.polarity_sign == +1
    assert selection.polarity_agrees_with_sum is False
    # The seed pair is scored, so the improvement is a real comparison and not
    # a claim. Compared in the frame the box shipped — its own committed-pair
    # ripple, derived in BOX_COMMITTED_RIPPLE_DB — at the honest tolerance an
    # ideal model earns against measured drivers (#2607 review C2).
    assert selection.seed_ripple_db > 10.0
    assert abs(
        selection.seed_ripple_db - BOX_COMMITTED_RIPPLE_DB
    ) < MODEL_VS_BOX_TOLERANCE_DB
    assert selection.ripple_db < 1.0
    assert selection.flatness_improvement_db > 10.0
    # The delay is not thrown away with the polarity. Correlation's delay is
    # inside the flat basin once the sign is right, so the regularization keeps
    # it — the selector changes what it must and nothing else.
    assert selection.delay_us == pytest.approx(SEED_DELAY_US, abs=1e-9)
    # And the search really was a search: both polarities across a grid whose
    # step derives from the corner, never a hardcoded microsecond count.
    assert all(
        abs(d) <= DELAY_BOUNDS_US[1]
        for d in (selection.delay_us, ANCHOR_DELAY_US)
    )


def test_a_delay_alone_cannot_rescue_the_inverted_pair():
    """Why polarity and delay are ONE decision, and why the objective needs
    both axes rather than a polarity fix bolted onto the old delay search.
    """
    freqs, W, T = _declared_branches()
    lo, hi = SESSION_CONTEXT["crossover_region_hz"]
    band = (freqs >= lo) & (freqs <= hi)

    span_us = 1e6 / FC_HZ  # one period at the corner: the ambiguity interval
    grid = [
        float(d)
        for d in np.linspace(
            ANCHOR_DELAY_US - span_us, ANCHOR_DELAY_US + span_us, 241,
        )
        if abs(d) <= DELAY_BOUNDS_US[1]
    ]
    assert len(grid) == 241, "the declared bound must not truncate this sweep"

    def _best(sign):
        ripples = [
            _ripple_db(freqs[band], _summed_db(freqs, W, T, sign, d, band)[0], lo, hi)
            for d in grid
        ]
        i = int(np.argmin(ripples))
        return ripples[i], grid[i]

    best_inverted, at_inverted = _best(-1)
    best_kept, at_kept = _best(+1)
    assert best_kept < 0.1
    assert best_inverted > 0.5
    assert best_inverted - best_kept > ALIGNMENT_FLAT_MINIMUM_EPSILON_DB
    # The declared pair is flat AT the measured arrival gap; the inverted one
    # has to walk most of a quarter period away from it to get close.
    assert at_kept == pytest.approx(ANCHOR_DELAY_US, abs=0.5 * span_us / 120)
    assert abs(at_inverted - ANCHOR_DELAY_US) > 200.0


def test_the_production_candidate_build_ships_the_committed_pair():
    """End to end through ``_build_candidate``: the same branches as impulse
    responses, the incident's seed as the ``AlignmentEstimate``, and the
    candidate that comes out carries the declared polarity plus the evidence a
    reader needs to see that correlation disagreed.
    """
    n_fft = 16_384
    freqs = np.fft.rfftfreq(n_fft, 1.0 / SR)
    region = SimpleNamespace(
        fc_hz=REGION["fc_hz"], order=REGION["order"],
        lower_driver=REGION["lower_driver"], upper_driver=REGION["upper_driver"],
    )
    sections = sections_by_role([region])
    # Both branches referenced to the SAME arrival index: `_aligned_branch_tf`
    # re-references each to its own peak anyway, and the frame the model reads
    # is `committed - anchor`, which the estimate below supplies.
    t0_s = 0.02
    phase = np.exp(-1j * 2.0 * np.pi * freqs * t0_s)
    woofer_ir = np.fft.irfft(
        crossover_response_complex(freqs, sections=sections["woofer"]) * phase, n=n_fft,
    )
    tweeter_ir = np.fft.irfft(
        crossover_response_complex(freqs, sections=sections["tweeter"])
        * 10.0 ** (-TRIM_T_DB / 20.0) * phase,
        n=n_fft,
    )
    alignment = AlignmentEstimate(
        delay_us=APPLIED["alignment_seed_delay_us"],
        raw_delay_us=APPLIED["alignment_seed_delay_us"],
        parallax_us=0.0,
        polarity=APPLIED["polarity"],
        polarity_sign=SEED_POLARITY_SIGN,
        confidence=APPLIED["alignment_confidence"],
        status=ALIGNMENT_OK,
        anchor_delay_us=ANCHOR_DELAY_US,
        snapped_delay_us=SEED_DELAY_US,
    )

    candidate, _predicted = _build_candidate(
        woofer_ir, tweeter_ir, SR, n_fft, FC_HZ,
        REGION["lower_driver"], REGION["upper_driver"], alignment, None,
        alignment_delay_bounds_us=DELAY_BOUNDS_US,
    )
    assert candidate.polarity == "normal"
    assert candidate.alignment_objective == ALIGNMENT_ESTIMATED_FLAT_SUM
    assert candidate.seed_polarity_sign == SEED_POLARITY_SIGN
    assert candidate.flatness_improvement_db > 0.5
    # Non-negative by construction: the seed pair is always one of the scored
    # candidates, so the committed pair can never be flatter-in-name-only.
    assert candidate.flatness_improvement_db >= -ALIGNMENT_FLAT_MINIMUM_EPSILON_DB
    assert abs(candidate.delay_us) <= DELAY_BOUNDS_US[1]


def test_the_measured_round_dips_where_the_model_puts_the_null():
    """The hardware half. The round's own retained VERIFY curves show the dip
    the model predicts, inside the crossover region — so this is a replay of a
    measured event, not a theory about one.
    """
    freqs = np.asarray(VERIFY_CURVES["freqs_hz"], dtype=float)
    measured = np.asarray(VERIFY_CURVES["measured_db"], dtype=float)
    predicted = np.asarray(VERIFY_CURVES["predicted_db"], dtype=float)
    lo, hi = SESSION_CONTEXT["crossover_region_hz"]
    region = (freqs >= lo) & (freqs <= hi)

    def _worst_dip(curve):
        centred = curve[region] - np.median(curve[region])
        i = int(np.argmin(centred))
        return float(centred[i]), float(freqs[region][i])

    measured_depth, measured_hz = _worst_dip(measured)
    predicted_depth, predicted_hz = _worst_dip(predicted)
    # A blend that should be flat by design is 4 dB down at its worst point.
    assert measured_depth < -3.0
    assert FC_HZ / 1.5 <= measured_hz <= FC_HZ * 1.5
    # The round's OWN model already put a dip in the same half-octave: the
    # prediction was not wrong about the speaker, the alignment it modelled was
    # wrong about the design.
    assert predicted_depth < -3.0
    assert abs(np.log2(predicted_hz / measured_hz)) < 0.5
