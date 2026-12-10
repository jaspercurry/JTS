# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict
from typing import Any, NamedTuple

import numpy as np
from scipy.optimize import least_squares

from jasper.audio_measurement.analysis import smooth_fractional_octave
from jasper.audio_measurement.band_ladders import BASS_ALIGNMENT_BAND_HZ
from jasper.audio_measurement.evidence_reasons import REASON_COVERAGE_SHORT, unavailable
from jasper.audio_measurement.trusted_band import TrustedBand, within_trusted
from jasper.audio_routes.output_topology import OutputTopology
from jasper.bass_extension.dynamic import LINKWITZ_SOURCE_HZ_MAX
from jasper.platform.speaker_layout import measurement_target_id

from .crossover_v2.bass_prescription import ADVISED_RANGES
from .crossover_v2.position_cycle import curve_band, measured_curve_band
from .design_inputs import declared_by_target
from .measurement_bass import qualified_bins
from .output_contract import bass_extension_output_indexes, classify_output_contract

#: The one enclosure :func:`sealed_fit`'s model describes.
SEALED = "sealed"


def smooth_bass_curve(grid: np.ndarray, values: np.ndarray) -> np.ndarray:
    indices = np.flatnonzero(np.isfinite(values))
    # A qualification gap cannot contribute power to either neighbouring region.
    for section in np.split(indices, np.flatnonzero(np.diff(indices) > 1) + 1):
        if section.size:
            values[section] = smooth_fractional_octave(grid[section], values[section], fraction=3)
    return values


class SealedFit(NamedTuple):
    corner_hz: float
    q: float
    residual_db: float
    level_db: float
    model_db: np.ndarray
    #: Per parameter (level, corner, Q): -1 on its lower bound, 1 on its upper, 0 inside (``least_squares``).
    active_mask: np.ndarray


def sealed_fit(freqs: np.ndarray, y_db: np.ndarray, lo: float, hi: float,
               smooth: Callable[[np.ndarray], np.ndarray] = lambda db: db) -> SealedFit:
    """2nd-order high-pass fit of a level curve over lo..hi Hz, its model put
    through ``smooth``, the smoothing the curve had: its corner, Q, rms miss,
    passband level, the fitted curve at the bins it read, and which parameters
    stopped on a bound."""
    sel = (freqs >= lo) & (freqs <= hi)

    def model(p):
        s = 1j * freqs[sel] / p[1]
        return smooth(p[0] + 20 * np.log10(np.abs(s * s / (s * s + s / p[2] + 1))))

    fit = least_squares(lambda p: model(p) - y_db[sel], x0=(np.median(y_db[sel]), 70.0, 0.7),
                        bounds=((-300, ADVISED_RANGES["source_hz"][0], ADVISED_RANGES["source_q"][0]),
                                (300, LINKWITZ_SOURCE_HZ_MAX, 3.0)))
    return SealedFit(float(fit.x[1]), float(fit.x[2]), float(np.sqrt(np.mean(fit.fun ** 2))), float(fit.x[0]),
                     y_db[sel] + fit.fun, fit.active_mask)


def bass_alignment(freqs_hz: np.ndarray, level_db: np.ndarray, band_hz: Sequence[float],
                   trusted: TrustedBand, qualified: np.ndarray) -> dict[str, Any]:
    """The sealed-box alignment one curve fits over ``band_hz`` clipped to its
    trusted band (ADR-0366), from its ``qualified`` bins alone, the curve and
    the model smoothed alike (ADR-0419): the Linkwitz transform's ``source_hz``
    and ``source_q`` (ADR-0359), the fit's rms miss and the bins it read. A band
    left with fewer qualified bins than the fit's three parameters, a corner or
    Q stopped on the fit's bound, or bins that do not straddle the corner
    cannot place it: its coverage gap, naming the trusted band that clipped the
    band and the qualified bins left."""
    grid, level = np.asarray(freqs_hz, dtype=float), np.asarray(level_db, dtype=float)
    within = within_trusted(band_hz, trusted)
    read = (np.asarray(qualified, dtype=bool) & np.isfinite(level) & (grid >= within[0]) & (grid <= within[1])
            if within else np.zeros(grid.shape, dtype=bool))
    count = int(np.count_nonzero(read))
    gap = {"band_hz": list(band_hz), "trusted_band": asdict(trusted), "qualified_bins": count,
           "curve_hz": [float(grid.min()), float(grid.max())] if grid.size else None}
    if count < 3:
        return unavailable(REASON_COVERAGE_SHORT, gap)

    def smoothed(values: np.ndarray) -> np.ndarray:
        full = np.full(grid.shape, np.nan)
        full[read] = values
        return smooth_bass_curve(grid, full)[read]

    freqs, level = grid[read], smoothed(level[read])
    fit = sealed_fit(freqs, level, freqs.min(), freqs.max(), smoothed)
    at_bound = [name for name, active in zip(("source_hz", "source_q"), fit.active_mask[1:]) if active]
    if at_bound or not freqs.min() < fit.corner_hz < freqs.max():
        return unavailable(REASON_COVERAGE_SHORT, {**gap, "source_hz": round(fit.corner_hz, 1),
                                                   "source_q": round(fit.q, 2), "at_bound": at_bound})
    return {"status": "available", "band_hz": [round(float(freqs.min()), 2), round(float(freqs.max()), 2)],
            "source_hz": round(fit.corner_hz, 1), "source_q": round(fit.q, 2), "residual_db": round(fit.residual_db, 2),
            "level_db": round(fit.level_db, 2), "freqs_hz": freqs.round(3).tolist(),
            "measured_db": level.round(3).tolist(), "model_db": fit.model_db.round(3).tolist()}


def take_alignment(record: Mapping[str, Any], curve: Mapping[str, Any], bands: Iterable[Mapping[str, Any]],
                   band_hz: Sequence[float] = BASS_ALIGNMENT_BAND_HZ) -> dict[str, Any]:
    """:func:`bass_alignment` of one take's banked ``curve`` as played through the room: inside the band
    banked on it, over the bins its bass ``bands`` qualify. A curve that cannot be read raises
    ``ValueError``; one banked with no band refuses by that field."""
    parsed = measured_curve_band(curve)
    if parsed is None:
        raise ValueError(f"the banked {curve.get('role')} curve is unreadable")
    freqs, level, (low, high) = parsed
    spoken = (freqs >= low) & (freqs <= high)
    freqs = freqs[spoken]
    return bass_alignment(freqs, level[spoken], band_hz, curve_band(record, curve), qualified_bins(freqs, bands))


def bass_enclosures(draft: Mapping[str, Any]) -> dict[str, str]:
    """Each measurement target the bass extension boosts and its declared ``enclosure_kind``, ``unknown`` when
    it declares none; none for a draft whose topology cannot be read."""
    try:
        contract = classify_output_contract(OutputTopology.from_mapping(draft.get("topology")))
    except ValueError:
        return {}
    boosted = bass_extension_output_indexes(contract)
    cabinets = declared_by_target(draft, "cabinet")
    return {target: (cabinets.get(target) or {}).get("enclosure_kind") or "unknown"
            for target in sorted({measurement_target_id(item.role, item.output_variant)
                                  for item in contract.assignments if item.physical_output_index in boosted})}
