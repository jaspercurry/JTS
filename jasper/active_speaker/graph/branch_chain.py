# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What ONE driver branch's emitted chain does to the program (#1808, #1809): where the driver radiates
(:func:`radiating_band_hz`), how much the branch puts above unity (:func:`branch_chain_peak_db`), and the evaluators and
grid that ``graph.headroom`` and the graph proofs read. Everything models the DIGITAL filter the graph runs, except
:func:`radiating_band_hz`, a policy threshold. It imports numpy, so callers that must start fast import it lazily.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

import numpy as np

from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.graph.rear_stage import (
    BRANCHES as REAR_BRANCHES, direct_allpass_filters, read_rear_calibration, rear_is_silent,
)
from jasper.audio_measurement.response.series_stats import magnitude_db
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.platform.biquad import (
    EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, RESPONSE_GRID_POINTS_PER_OCTAVE, RESPONSE_NYQUIST_HZ, RESPONSE_SAMPLE_RATE_HZ,
    SHELF_BIQUAD_TYPES, FilterSpec, biquad_coeffs, headroom_charge_db,
)

# How far down its own crossover a driver still counts as RADIATING, dB (#1809). An ATTENUATION, not Fc: at Fc an LR4
# branch is already 6 dB down. 3 dB puts an LR4 woofer's edge at 0.801*Fc and a tweeter's at 1.248*Fc.
CROSSOVER_EDGE_ATTENUATION_DB: float = 3.0

# What ``biquad.HEADROOM_MARGIN_DB`` covers on this grid: the worst measured residue between filter centres is 0.1913
# dB, and <=0.18 dB from 14 to 22 kHz with the linear tail. From ~22 kHz to Nyquist the residue EXCEEDS the margin (1.04
# dB at the fit engine's own rails, 3.77 dB with unbounded Q, which the runtime contract does not bound): the -1.0 dB
# per-driver limiters are the backstop there.

# Above this corner the background steps linearly (#2850). A constant fraction of an octave GROWS in Hz (315.6 Hz at
# 21.7 kHz), and a close mixed-sign Peaking pair up there peaks between two bins AND outside the hull of its own
# centres. #2850's worst case (+10.01 dB Q 3.67 at 23632.6 Hz with -9.53 dB Q 5.58 at 23648.1 Hz, true peak 4.0576 dB)
# reads 2.4460 dB on a geometric background, a residue over ``HEADROOM_MARGIN_DB``, and 3.7695 dB with the tail. The
# corner is 14 kHz and not 18 kHz because the residue passes 0.25 dB nearer 14 kHz (worst 0.4910 dB at a 16.96 kHz
# centre over 2,500 in-band trials).
_GRID_HF_TAIL_FROM_HZ: float = 14000.0
_GRID_HF_TAIL_STEP_HZ: float = 25.0

# The background every chain peak is read on, over the full domain and not the audio band (#2758): a real example peaks
# 6.8728 dB at 21500.6 Hz and read 0.8596 on a 20 Hz-20 kHz background. Not the fit's 150 Hz-floored
# ``DEFAULT_ENVELOPE_GRID_HZ``: the graph proof reads this grid on an untrusted graph and must see a boost at 60 Hz.
# :func:`_evaluation_grid` adds each filter's own frequency, which is what makes a narrow filter's peak visible.
CHAIN_GRID_HZ: np.ndarray = np.unique(np.concatenate([
    np.geomspace(
        EVALUABLE_HZ_MIN,
        EVALUABLE_HZ_MAX,
        round(
            RESPONSE_GRID_POINTS_PER_OCTAVE
            * math.log2(EVALUABLE_HZ_MAX / EVALUABLE_HZ_MIN)
        ) + 1,
    ),
    np.arange(_GRID_HF_TAIL_FROM_HZ, EVALUABLE_HZ_MAX, _GRID_HF_TAIL_STEP_HZ),
]))
CHAIN_GRID_HZ.flags.writeable = False

# A shelf's extremum is its ASYMPTOTE, past its corner, so a shelf near a domain edge has no sample near its own
# extreme (#2846: a +12 dB Lowshelf at 1.8 Hz read 10.7063 dB, and at or below 1.0 Hz half its gain). Each shelf adds
# ``freq / K`` (Lowshelf) or ``freq * K`` (Highshelf). K = 32 holds the worst residual under 1e-4 dB across Q 0.05-50
# and |gain| <= 24 dB, an order below ``PEAK_EPS_DB``.
_SHELF_ASYMPTOTE_RATIO: float = 32.0


def _evaluation_grid(
    filters: Sequence[Mapping[str, Any]], grid_hz: np.ndarray | None,
) -> np.ndarray:
    """``grid_hz`` (or :data:`CHAIN_GRID_HZ`) with every filter's own centre, the midpoint of each adjacent centre
    pair, the shelf asymptotes and the two domain edges.

    Tamper hardening, not optional: a fixed log grid is blind to anything narrower than its spacing (a +12 dB Q-2000
    Peaking filter between two bins reads -0.0 dB), and centres alone under-read a between-centres peak by up to 0.58
    dB. A centre goes in up to NYQUIST, not only up to :data:`~jasper.platform.biquad.EVALUABLE_HZ_MAX`; past it the
    background reads the mirrored extremum to within 0.103 dB.
    """
    base = CHAIN_GRID_HZ if grid_hz is None else np.asarray(grid_hz, dtype=np.float64)
    extra = [EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX]
    centres = sorted(
        freq for entry in filters
        if 0.0 < (freq := float(entry.get("freq") or 0.0)) < RESPONSE_NYQUIST_HZ
    )
    extra.extend(centres)
    extra.extend(
        math.sqrt(lower * upper) for lower, upper in zip(centres, centres[1:])
    )
    extra.extend(_shelf_asymptotes(filters))
    return np.unique(np.concatenate([base, np.asarray(extra, dtype=np.float64)]))


def _shelf_asymptotes(filters: Sequence[Mapping[str, Any]]) -> list[float]:
    """One sample per shelf, past its corner where its extremum is (#2846).

    A Lowshelf's may sit below ``EVALUABLE_HZ_MIN``: a grid point is a place to evaluate, not a claim about the
    domain. A Highshelf's stops at Nyquist, where the bilinear transform puts its infinite-frequency asymptote
    exactly.
    """
    out: list[float] = []
    for entry in filters:
        kind = str(entry.get("biquad_type") or "")
        freq = float(entry.get("freq") or 0.0)
        if kind not in SHELF_BIQUAD_TYPES or not freq > 0.0:
            continue
        out.append(
            freq / _SHELF_ASYMPTOTE_RATIO if kind == "Lowshelf"
            else min(freq * _SHELF_ASYMPTOTE_RATIO, RESPONSE_NYQUIST_HZ)
        )
    return out


class RoleProtectionDisagrees(ValueError):
    """Two outputs of one role confirm different protection sections.

    The emitted role chain is ONE grouped pipeline step over every output of the role. A union would apply a rear-only
    high-pass to the front driver, so this refuses.
    """

    code = "role_protection_sections_disagree"

    def __init__(self, role: str) -> None:
        self.role = role
        super().__init__(f"{self.code}:{role}")


def confirmed_protection_sections(
    safety_profile: Mapping[str, Any], role_targets: Mapping[str, str] | None = None,
) -> dict[str, tuple[CrossoverSection, ...]]:
    targets = safety_profile.get("targets")
    if not isinstance(targets, list):
        raise ValueError("confirmed safety profile has no target list")
    out: dict[str, tuple[CrossoverSection, ...]] = {}
    requested = (role_targets.items() if role_targets is not None else (
        (target["role"], target["target_fingerprint"]) for target in targets
    ))
    # The fingerprint alone identifies ONE physical target; a cardioid speaker's role carries more than one (ADR-0316),
    # and its rear rides the role's protection chain.
    for key, fingerprint in sorted(requested):
        matches = [
            target for target in targets
            if isinstance(target, Mapping)
            and target.get("target_fingerprint") == fingerprint
        ]
        if len(matches) != 1:
            raise ValueError(f"confirmed protection target is not unique for {key}")
        role = str(matches[0].get("role") or "")
        raw_filters = matches[0].get("required_protection_filters")
        if not isinstance(raw_filters, list):
            raise ValueError(f"confirmed protection filters are missing for {role}")
        sections: list[CrossoverSection] = []
        for raw in raw_filters:
            if not isinstance(raw, Mapping) or raw.get("kind") not in {
                "highpass", "lowpass",
            }:
                raise ValueError(f"confirmed protection filter is invalid for {role}")
            cutoff = float(raw.get("cutoff_hz", 0.0))
            slope = float(raw.get("minimum_slope_db_per_octave", 0.0))
            order = next((value for value in (2, 4, 8) if value * 6.0 >= slope), 0)
            if not (math.isfinite(cutoff) and math.isfinite(slope)) or cutoff <= 0 or not order:
                raise ValueError(f"confirmed protection filter is unsupported for {role}")
            sections.append(CrossoverSection(cutoff, order, raw["kind"] == "highpass"))
        if role in out and out[role] != tuple(sections):
            raise RoleProtectionDisagrees(role)
        out[role] = tuple(sections)
    return out


def crossover_response_db(
    freqs_hz: np.ndarray, sections: Sequence[CrossoverSection],
) -> np.ndarray:
    """The magnitude ``sections`` apply, dB, from the DIGITAL sections CamillaDSP realizes: the analog closed form
    under-reads a branch's output by up to 1.02 dB (LR4) / 1.58 dB (LR2) at a 10 kHz crossover. Never positive.
    """
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    total_db = np.zeros(freqs.shape, dtype=np.float64)
    for section in sections:
        pass_magnitude = np.sqrt(
            np.abs(crossover_response_complex(freqs, (section,)))
        )
        total_db += 40.0 * np.log10(np.maximum(pass_magnitude, 1e-12))
    return total_db


def crossover_response_complex(
    freqs_hz: np.ndarray, sections: Sequence[CrossoverSection],
) -> np.ndarray:
    """Exact complex response of the digital Linkwitz-Riley ``sections``: order N is two Butterworth passes of N/2."""
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    total = np.ones(freqs.shape, dtype=np.complex128)
    for section in sections:
        pass_response = butterworth_response(
            freqs,
            fc_hz=section.fc_hz,
            order=max(int(section.order), 1) // 2 or 1,
            highpass=section.highpass,
        )
        total = total * pass_response * pass_response
    return total


def butterworth_response(
    freqs_hz: np.ndarray, *, fc_hz: float, order: int, highpass: bool,
) -> np.ndarray:
    """Exact complex response of ONE digital Butterworth pass, as CamillaDSP's ``ButterworthHighpass`` and
    ``ButterworthLowpass`` combos realise it: ``order // 2`` biquads, plus the leftover real pole when ``order`` is odd.
    """
    fc = max(float(fc_hz), 1e-9)
    response = chain_response(
        [
            {
                "biquad_type": "Highpass" if highpass else "Lowpass",
                "freq": fc, "q": q, "gain": 0.0,
            }
            for q in _butterworth_qs(order)
        ],
        freqs_hz,
    )
    if order % 2:
        response = response * _first_order_response(
            freqs_hz, fc_hz=fc, highpass=highpass
        )
    return response


def _butterworth_qs(order: int) -> list[float]:
    """The pole Qs of a Butterworth filter, one per biquad; an odd order's real pole is
    :func:`_first_order_response`'s.
    """
    return [
        1.0 / (2.0 * math.sin(math.pi * (2 * k + 1) / (2 * order)))
        for k in range(order // 2)
    ]


def _first_order_response(
    freqs_hz: np.ndarray, *, fc_hz: float, highpass: bool,
) -> np.ndarray:
    """One first-order digital section, with the ``tan`` prewarp ``biquad_coeffs`` uses."""
    k = math.tan(math.pi * fc_hz / RESPONSE_SAMPLE_RATE_HZ)
    b0 = (k / (1.0 + k)) if not highpass else (1.0 / (1.0 + k))
    b1 = b0 if not highpass else -b0
    a1 = (k - 1.0) / (k + 1.0)
    z = np.exp(
        -1j * 2.0 * np.pi
        * np.asarray(freqs_hz, dtype=np.float64) / RESPONSE_SAMPLE_RATE_HZ
    )
    return (b0 + b1 * z) / (1.0 + a1 * z)


def radiating_band_hz(
    sections: Sequence[CrossoverSection],
    *,
    edge_attenuation_db: float = CROSSOVER_EDGE_ATTENUATION_DB,
) -> tuple[float, float]:
    """The span, Hz, where this branch is within ``edge_attenuation_db`` of full output (#1809); ``(0.0, inf)`` for no
    sections, EMPTY (``lo > hi``) for a mid between two crossovers closer than their own edges.

    Solved from the ANALOG LR prototype on purpose: it puts the edge slightly INSIDE the digital filter's 3 dB point
    (LR4: -2.98 dB at 2 kHz, -2.43 at 10 kHz), so the fit may add level over slightly less of the spectrum, never more.
    """
    if edge_attenuation_db <= 0.0:
        raise ValueError(
            f"edge_attenuation_db must be positive (got {edge_attenuation_db})"
        )
    lo_hz, hi_hz = 0.0, math.inf
    ratio = 10.0 ** (edge_attenuation_db / 20.0)
    for section in sections:
        order = max(int(section.order), 1)
        if section.highpass:
            r = 1.0 / ratio
            lo_hz = max(lo_hz, section.fc_hz * (r / (1.0 - r)) ** (1.0 / order))
        else:
            hi_hz = min(hi_hz, section.fc_hz * (ratio - 1.0) ** (1.0 / order))
    return lo_hz, hi_hz


def _biquad_response(spec: FilterSpec, freqs: np.ndarray) -> np.ndarray:
    """:func:`~jasper.platform.biquad.filter_response_complex` over a numpy grid."""
    b0, b1, b2, a0, a1, a2 = biquad_coeffs(spec.biquad_type, spec.freq, spec.gain, spec.q)
    w = 2.0 * np.pi * np.maximum(freqs, 1e-6) / RESPONSE_SAMPLE_RATE_HZ
    # Two exponentials on purpose: the terms of each sum cancel near DC, where a Horner form in one of them moves a low,
    # narrow filter by up to 2e-4 dB.
    z1, z2 = np.exp(-1j * w), np.exp(-2j * w)
    num = b0 + b1 * z1 + b2 * z2
    den = a0 + a1 * z1 + a2 * z2
    # A filter centred on Nyquist can read 0/0 there: unity, as in the scalar evaluator.
    return np.divide(num, den, out=np.ones_like(num), where=den != 0)


def chain_response(
    filters: Sequence[Mapping[str, Any]], freqs_hz: np.ndarray,
) -> np.ndarray:
    """The COMPLEX response a cascade of ``{biquad_type, freq, q, gain}`` records applies at ``freqs_hz``. A record
    with no ``q`` gets the width the emitter writes for that shape.
    """
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    total = np.ones(freqs.shape, dtype=np.complex128)
    for entry in filters:
        q = entry.get("q")
        biquad_type = str(entry.get("biquad_type") or "Peaking")
        spec = FilterSpec(
            name="chain",
            biquad_type=biquad_type,
            freq=float(entry.get("freq") or 0.0),
            gain=float(entry.get("gain") or 0.0),
            # ``emit_filter_spec`` DROPS a record's shelf q and writes SHELF_Q.
            q=None if biquad_type in SHELF_BIQUAD_TYPES or not q else float(q),
        )
        total = total * _biquad_response(spec, freqs)
    return total


#: CamillaDSP ``BiquadCombo`` shapes: is the pass a high-pass?
_COMBO_HIGHPASS: dict[str, bool] = {
    "ButterworthHighpass": True,
    "ButterworthLowpass": False,
    "LinkwitzRileyHighpass": True,
    "LinkwitzRileyLowpass": False,
}

_RBJ_BIQUAD_TYPES: frozenset[str] = frozenset(
    {"Lowpass", "Highpass", "Notch", "Peaking", "Lowshelf", "Highshelf"}
)


#: Samples either side of every filter centre, octaves. The 1/48 octave background does not resolve the extremum of a
#: SUM of branches: a narrow all-pass rotates one branch through 360 degrees across a span of order ``fc / q``, and
#: the summed peak lands beside the centre. 1/12 octave holds an all-pass at the document's q ceiling to within 0.05
#: dB of a 400k-point reference.
_CENTRE_NEIGHBOUR_OCTAVES: tuple[float, ...] = (1.0 / 48.0, 1.0 / 24.0, 1.0 / 12.0)


def camilla_evaluation_grid(filters: Sequence[Mapping[str, Any]]) -> np.ndarray:
    """:func:`_evaluation_grid` plus :data:`_CENTRE_NEIGHBOUR_OCTAVES` either side of each centre.

    Pass EVERY filter of every chain that will be summed: the sum's extremum can sit at any one chain's feature.
    """
    records = [
        {
            "biquad_type": str(spec["parameters"]["type"]),
            "freq": float(spec["parameters"]["freq"]),
        }
        for spec in filters
    ]
    neighbours: list[float] = []
    for record in records:
        for octaves in _CENTRE_NEIGHBOUR_OCTAVES:
            for ratio in (2.0 ** octaves, 2.0 ** -octaves):
                freq = record["freq"] * ratio
                if 0.0 < freq <= RESPONSE_NYQUIST_HZ:
                    neighbours.append(freq)
    grid = _evaluation_grid(records, None)
    if not neighbours:
        return grid
    return np.unique(
        np.concatenate([grid, np.asarray(neighbours, dtype=np.float64)])
    )


def camilla_filter_response(
    filters: Sequence[Mapping[str, Any]], freqs_hz: np.ndarray,
) -> np.ndarray:
    """Complex response of CamillaDSP ``Biquad``/``BiquadCombo`` definitions (``{"type", "parameters"}``).

    An unmodelled type raises: a silently skipped filter would UNDER-report a peak. Not via :func:`chain_response`: that
    record's shelf ``q`` is dropped for ``SHELF_Q``, while a shelf defined here runs, and is charged, at its declared
    ``q``.

    ``Allpass`` has no coefficient set of its own: over the shared RBJ denominator ``2*Notch - 1`` is the allpass
    numerator term for term.
    """
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    total = np.ones(freqs.shape, dtype=np.complex128)

    def biquad(shape: str, freq: float, q: float, gain: float = 0.0) -> np.ndarray:
        return _biquad_response(FilterSpec("chain", shape, freq, gain, q), freqs)

    for spec in filters:
        params = spec["parameters"]
        shape = str(params["type"])
        freq = float(params["freq"])
        if str(spec["type"]) == "BiquadCombo":
            highpass = _COMBO_HIGHPASS[shape]
            order = max(int(params["order"]), 1)
            total = total * (
                crossover_response_complex(
                    freqs, (CrossoverSection(fc_hz=freq, order=order, highpass=highpass),),
                )
                if shape.startswith("LinkwitzRiley")
                else butterworth_response(freqs, fc_hz=freq, order=order, highpass=highpass)
            )
            continue
        q = float(params["q"])
        if shape == "Allpass":
            total = total * (2.0 * biquad("Notch", freq, q) - 1.0)
            continue
        if shape not in _RBJ_BIQUAD_TYPES:
            raise ValueError(f"{shape} is not a modelled biquad")
        total = total * biquad(shape, freq, q, float(params.get("gain") or 0.0))
    return total


def rear_stage_chain_response(
    chain: Mapping[str, Any], freqs: np.ndarray,
) -> np.ndarray:
    """One rear branch's complex response, as ``graph.rear_stage.compile_rear_stage`` emits it."""
    if chain["muted"]:
        return np.zeros(freqs.shape, dtype=np.complex128)
    scale = 10.0 ** (float(chain["gain_db"]) / 20.0)
    response = np.full(
        freqs.shape, -scale if chain["inverted"] else scale, dtype=np.complex128,
    )
    if chain["filters"]:
        response = response * camilla_filter_response(chain["filters"], freqs)
    if chain["delay_ms"]:
        response = response * np.exp(-2j * np.pi * freqs * (float(chain["delay_ms"]) / 1000.0))
    return response


def rear_stage_response(
    document: Mapping[str, Any], freqs: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """``(rear sum, direct path)`` of a validated rear calibration document.

    The direct path is the all-pass sections alone, the same on the front woofer and the tweeter, so its magnitude is 1
    (ADR-0480). A muted rear sums to zero: the compiled stage's own output gain carries the mute.
    """
    summed = np.zeros(freqs.shape, dtype=np.complex128)
    if not rear_is_silent(document):
        for name in REAR_BRANCHES:
            summed = summed + rear_stage_chain_response(document["rear"][name], freqs)
    direct = camilla_filter_response(direct_allpass_filters(document), freqs)
    return summed, direct


def rear_excess(rear: Mapping[str, Any] | None, detector_hz: float, floor_hz: float) -> dict[str, Any]:
    """How far the rear woofer's output runs over the front's from ``floor_hz`` to the detector's corner: its peak, dB,
    never below 0, and where. The detector reads the front and the amplifier clips on the louder channel, so the bass
    threshold gives this much up (ADR-0480). ``None`` or an empty ``rear`` is no rear stage."""
    if not rear:
        return {"db": 0.0, "at_hz": None}
    freqs = np.geomspace(floor_hz, max(floor_hz, detector_hz), 64)
    summed, direct = rear_stage_response(read_rear_calibration(rear, sample_rate=DEFAULT_SAMPLE_RATE), freqs)
    level = 20.0 * np.log10(np.maximum(np.abs(summed), 1e-12) / np.abs(direct))
    peak = int(np.argmax(level))
    return {"db": round(max(0.0, float(level[peak])), 2), "at_hz": round(float(freqs[peak]), 1)}


def branch_chain_peak_db(
    filters: Sequence[Mapping[str, Any]],
    *,
    sections: Sequence[CrossoverSection] = (),
    trim_db: float = 0.0,
) -> float:
    """The peak of ``crossover ⊗ linearization ⊗ trim``, dB (#1808): the gain this branch applies to the program at its
    loudest frequency. The SUM of the positive filter gains is no substitute: a real JTS3 profile sums to 22.458 dB and
    peaks at +4.00 dB. ``trim_db`` is <= 0.
    """
    return branch_chain_peak(filters, sections=sections, trim_db=trim_db)[0]


def branch_chain_peak(
    filters: Sequence[Mapping[str, Any]],
    *,
    sections: Sequence[CrossoverSection] = (),
    trim_db: float = 0.0,
) -> tuple[float, float]:
    """:func:`branch_chain_peak_db` AND the frequency of that peak; ``nan`` for a chain with no positive gain, never
    0.0, which would read as DC.
    """
    if not any(float(f.get("gain") or 0.0) > 0.0 for f in filters):
        return min(0.0, float(trim_db)), math.nan
    grid = _evaluation_grid(filters, None)
    level_db = magnitude_db(chain_response(filters, grid)) + crossover_response_db(grid, sections) + float(trim_db)
    index = int(np.argmax(level_db))
    return float(level_db[index]), float(grid[index])


def branch_headroom_db(
    filters: Sequence[Mapping[str, Any]],
    *,
    sections: Sequence[CrossoverSection] = (),
    trim_db: float = 0.0,
) -> float:
    """:func:`headroom_charge_db` of :func:`branch_chain_peak_db`."""
    return headroom_charge_db(
        branch_chain_peak_db(filters, sections=sections, trim_db=trim_db)
    )
