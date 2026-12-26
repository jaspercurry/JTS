# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""RBJ biquad filters: the shared value types, the response evaluator, and the
headroom charge a peak costs.

:func:`biquad_coeffs` is the model of what CamillaDSP realises. Stdlib-only:
socket-activated web surfaces and resident daemons import it without NumPy.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

# The rate CamillaDSP's pipeline and every emitted biquad runs at
# (``camilla.config_contract.DEFAULT_SAMPLE_RATE`` aliases this).
RESPONSE_SAMPLE_RATE_HZ = 48000
RESPONSE_NYQUIST_HZ = 0.5 * RESPONSE_SAMPLE_RATE_HZ


@dataclass(frozen=True)
class PeqFilter:
    """A CamillaDSP peaking EQ."""

    freq: float
    q: float
    gain: float


def total_positive_boost_db(filters: Iterable[PeqFilter]) -> float:
    """The sum of positive gains across peaking filters, dB: a room layer's boost
    spend. Not the headroom it costs, which is the netted peak
    (:func:`peaking_cascade_peak_db`)."""
    return max(0.0, sum(f.gain for f in filters if f.gain > 0.0))


# A gain below this is a no-op and is dropped before emission.
FILTER_EPSILON_DB = 0.05

# These shape the response without a gain term, so being present makes them
# active (`FilterSpec.active`).
GAINLESS_BIQUAD_TYPES = frozenset({"Highpass", "Lowpass", "Notch"})
SHELF_BIQUAD_TYPES = frozenset({"Lowshelf", "Highshelf"})

# The steepness every preference-EQ and linearization shelf is both MODELLED and
# EMITTED at: the Butterworth (no-overshoot) shelf Q. A shelf in those domains
# carries no steepness field, because a shelf emitted at any other Q would be a
# filter their evaluators cannot see. A rear calibration shelf (ADR-0318) does
# declare a q, which :func:`biquad_coeffs` honours.
#
# CamillaDSP's ``slope: 6.0`` is NOT Butterworth. Its advanced shelf takes
# S = slope/12 and derives
#     Q = 1 / sqrt((A + 1/A) * (1/S - 1) + 2),   A = 10**(gain/40)
# (CamillaDSP src/filters/biquad.rs), so Butterworth is ``slope: 12``. At
# ``slope: 6`` the realized Q collapses with gain (0.476 at -11 dB) and the curve
# misses the modelled one by up to 1.7 dB. Emit ``q``: unlike ``slope``, its
# meaning does not depend on the band's gain.
SHELF_Q: float = 1.0 / math.sqrt(2.0)

# Decimals for SHELF_Q in CamillaDSP YAML. ``camilla.emit.fmt``'s 4 decimals leave
# 0.7071, ~5e-5 dB of realized-vs-modelled mismatch; seven put the emitted filter
# within ~1.3e-7 dB, inside the PEQ parity suite's 1e-6 dB tolerance.
SHELF_Q_EMIT_DECIMALS = 7


@dataclass(frozen=True)
class FilterSpec:
    """A bounded filter definition (preference EQ band). ``q`` is None for a
    shelf: see :data:`SHELF_Q`."""

    name: str
    biquad_type: str
    freq: float
    gain: float
    q: float | None = None

    def active(self) -> bool:
        if self.biquad_type in GAINLESS_BIQUAD_TYPES:
            return True
        return abs(self.gain) >= FILTER_EPSILON_DB


# The floor biquad_coeffs clamps q to, and the smallest Q that
# jasper.camilla.emit.fmt's 4 decimals spell (below it the YAML says "q: 0.0000",
# which fails at apply time). Below this the evaluator silently widens the filter
# and the emitter silently truncates it.
EVALUABLE_Q_MIN = 1e-4

# Above this Q, alpha = sin(w0)/(2Q) nears f64 epsilon of 1 in the Peaking
# "1 +/- alpha/amp" and the two stop cancelling: measured +6.99 dB REALIZED from a
# requested -3.0 dB CUT at Q 8e14, exact unity pole radius by Q 1e16. The ceiling
# keeps alpha/amp >= ~1e-8 across the audio band, so a cut's |H| <= 1 holds in the
# arithmetic too.
EVALUABLE_Q_MAX = 1e6

# The span every chain peak is taken over, and the one a per-driver prescribed
# filter must sit in, Hz. At its edges a Peaking cut at EVALUABLE_Q_MAX lifts f64
# round-off to about -146 dBFS, under the 24-bit floor; at the extremes the
# emitter spells (1e-4 Hz, 23,999.9999 Hz), to about -28 dBFS (ADR-0367).
EVALUABLE_HZ_MIN = 1.0
EVALUABLE_HZ_MAX = 0.4999 * RESPONSE_SAMPLE_RATE_HZ


def biquad_coeffs(
    biquad_type: str, freq: float, gain_db: float, q: float | None,
    *, sample_rate_hz: float = RESPONSE_SAMPLE_RATE_HZ,
) -> tuple[float, float, float, float, float, float]:
    """RBJ Audio EQ Cookbook biquad coefficients (un-normalised), the digital
    biquad family CamillaDSP realises: https://www.w3.org/TR/audio-eq-cookbook/

    ``q`` None falls back to the width the emitter writes: ``SHELF_Q`` for a
    shelf, 1.0 elsewhere. A shelf that declares a q is evaluated at it, because
    CamillaDSP honours it: reading a rear calibration shelf (q up to 1.0) at
    ``SHELF_Q`` under-reports its corner peak by up to 0.78 dB.

    MUST match biquadCoeffs() in deploy/assets/sound-profile/js/eq-math.js for
    every input the /sound/ UI can produce (which has no shelf q). Both are
    checked against tests/fixtures/peq_response_fixture.json.

    ``sample_rate_hz`` is the emitted graph's rate unless a caller filters a
    signal recorded at another.
    """
    w0 = 2.0 * math.pi * max(freq, 1e-6) / sample_rate_hz
    cw = math.cos(w0)
    sw = math.sin(w0)
    if q is None:
        q = SHELF_Q if biquad_type in SHELF_BIQUAD_TYPES else 1.0
    alpha = sw / (2.0 * max(q, EVALUABLE_Q_MIN))
    if biquad_type == "Lowpass":
        return ((1 - cw) / 2, 1 - cw, (1 - cw) / 2, 1 + alpha, -2 * cw, 1 - alpha)
    if biquad_type == "Highpass":
        return ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2, 1 + alpha, -2 * cw, 1 - alpha)
    if biquad_type == "Notch":
        return (1.0, -2 * cw, 1.0, 1 + alpha, -2 * cw, 1 - alpha)
    amp = 10.0 ** (gain_db / 40.0)
    if biquad_type == "Lowshelf":
        beta = 2.0 * math.sqrt(amp) * alpha
        return (
            amp * ((amp + 1) - (amp - 1) * cw + beta),
            2 * amp * ((amp - 1) - (amp + 1) * cw),
            amp * ((amp + 1) - (amp - 1) * cw - beta),
            (amp + 1) + (amp - 1) * cw + beta,
            -2 * ((amp - 1) + (amp + 1) * cw),
            (amp + 1) + (amp - 1) * cw - beta,
        )
    if biquad_type == "Highshelf":
        beta = 2.0 * math.sqrt(amp) * alpha
        return (
            amp * ((amp + 1) + (amp - 1) * cw + beta),
            -2 * amp * ((amp - 1) + (amp + 1) * cw),
            amp * ((amp + 1) + (amp - 1) * cw - beta),
            (amp + 1) - (amp - 1) * cw + beta,
            2 * ((amp - 1) - (amp + 1) * cw),
            (amp + 1) - (amp - 1) * cw - beta,
        )
    return (
        1 + alpha * amp,
        -2 * cw,
        1 - alpha * amp,
        1 + alpha / amp,
        -2 * cw,
        1 - alpha / amp,
    )


def freq_trig(freqs: Iterable[float]) -> list[tuple[float, float, float, float]]:
    """Per-frequency (cos ω, sin ω, cos 2ω, sin 2ω) at the response rate. The trig
    is the bulk of the per-point cost, so a multi-band sum computes it once."""
    table: list[tuple[float, float, float, float]] = []
    for freq in freqs:
        w = 2.0 * math.pi * max(float(freq), 1e-6) / RESPONSE_SAMPLE_RATE_HZ
        table.append((math.cos(w), math.sin(w), math.cos(2.0 * w), math.sin(2.0 * w)))
    return table


def filter_response_db(
    spec: FilterSpec,
    freqs: Iterable[float],
    trig: list[tuple[float, float, float, float]] | None = None,
) -> list[float]:
    """Magnitude response in dB of one biquad across ``freqs``. Cascading is exact
    in dB, so callers sum per-band results; share one ``trig`` table
    (:func:`freq_trig`) across the bands."""
    b0, b1, b2, a0, a1, a2 = biquad_coeffs(
        spec.biquad_type, spec.freq, spec.gain, spec.q
    )
    if trig is None:
        trig = freq_trig(freqs)
    out: list[float] = []
    for c1, s1, c2, s2 in trig:
        num_re = b0 + b1 * c1 + b2 * c2
        num_im = -(b1 * s1 + b2 * s2)
        den_re = a0 + a1 * c1 + a2 * c2
        den_im = -(a1 * s1 + a2 * s2)
        num = num_re * num_re + num_im * num_im
        den = den_re * den_re + den_im * den_im
        out.append(10.0 * math.log10(max(num / den, 1e-12)) if den > 0.0 else 0.0)
    return out


def filter_response_complex(
    spec: FilterSpec,
    freqs: Iterable[float],
    trig: list[tuple[float, float, float, float]] | None = None,
) -> list[complex]:
    """Complex response H(e^{jω}) of one biquad across ``freqs``.

    Keep the phase wherever a correction is applied to a branch that is then
    summed with another: a crossover sum is phase-dominated, so a zero-phase
    ``10**(db/20)`` scale mispredicts it. Not floored like
    :func:`filter_response_db`, because that would break the phase.
    """
    coeffs = biquad_coeffs(spec.biquad_type, spec.freq, spec.gain, spec.q)
    return biquad_response_complex(coeffs, freq_trig(freqs) if trig is None else trig)


def biquad_response_complex(
    coeffs: tuple[float, float, float, float, float, float],
    trig: list[tuple[float, float, float, float]],
) -> list[complex]:
    """Complex response of raw ``(b0, b1, b2, a0, a1, a2)`` over a :func:`freq_trig` grid."""
    b0, b1, b2, a0, a1, a2 = coeffs
    out: list[complex] = []
    for c1, s1, c2, s2 in trig:
        num = complex(b0 + b1 * c1 + b2 * c2, -(b1 * s1 + b2 * s2))
        den = complex(a0 + a1 * c1 + a2 * c2, -(a1 * s1 + a2 * s2))
        out.append(num / den if den != 0 else complex(1.0, 0.0))
    return out


# A peak at or under this is unity, dB: uncharged, and the verifier's slack on a
# charged peak. The emitter spells gain, frequency and q to 4 decimals, so a graph
# charged exactly can read a hair above unity; an analytic 0 dB reads about 1e-4.
PEAK_EPS_DB: float = 1e-3

# Added to a netted peak over PEAK_EPS_DB when charging headroom, dB: the grid's
# between-sample residue plus the emitter's 4-decimal rounding. Equals the active
# graph's -1 dBFS limiter threshold
# (``graph.emit.filters.BASELINE_LIMITER_CLIP_LIMIT_DB``).
HEADROOM_MARGIN_DB: float = 1.0

# Points per octave of the log response grid.
RESPONSE_GRID_POINTS_PER_OCTAVE: int = 48


def headroom_charge_db(peak_db: float) -> float:
    """The attenuation a program peaking at ``peak_db`` needs, dB (ADR-0385)."""
    if peak_db <= PEAK_EPS_DB:
        return 0.0
    return float(peak_db) + HEADROOM_MARGIN_DB


def peaking_cascade_response_db(
    filters: Sequence[PeqFilter], low_hz: float, high_hz: float,
) -> tuple[list[float], list[float]]:
    """A series cascade of one or more Peaking ``filters`` from ``low_hz`` to
    ``high_hz``: its grid, and its summed response on that grid, dB.

    The grid is :data:`RESPONSE_GRID_POINTS_PER_OCTAVE` log-spaced points with
    both ends, plus each filter's own centre inside the span, where a lone
    filter reads its gain.
    """
    steps = max(1, math.ceil(RESPONSE_GRID_POINTS_PER_OCTAVE * math.log2(high_hz / low_hz)))
    grid = sorted({*(low_hz * (high_hz / low_hz) ** (step / steps) for step in range(steps + 1)),
                   *(f.freq for f in filters if low_hz <= f.freq <= high_hz)})
    trig = freq_trig(grid)
    return grid, [sum(values) for values in zip(*(
        filter_response_db(FilterSpec("room", "Peaking", f.freq, f.gain, f.q), grid, trig)
        for f in filters))]


def peaking_cascade_peak_db(filters: Sequence[PeqFilter]) -> float:
    """The netted peak of a series cascade of Peaking ``filters``, dB re unity:
    cuts net against boosts (ADR-0399). The evaluable span is widened to hold
    every centre below Nyquist, so a lone boost reads its gain. A cascade with no
    boost never leaves unity and returns 0.0.
    """
    if not any(f.gain > 0.0 for f in filters):
        return 0.0
    centres = [f.freq for f in filters if 0.0 < f.freq < RESPONSE_NYQUIST_HZ]
    return max(peaking_cascade_response_db(
        filters, min([EVALUABLE_HZ_MIN, *centres]), max([EVALUABLE_HZ_MAX, *centres]),
    )[1])
