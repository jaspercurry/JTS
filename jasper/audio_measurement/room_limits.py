# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Every code-computed limit on a Layer-3 room candidate, as pure numpy.

Three families, one owner: the per-frequency cut depth the cross-position
spread supports; the taper that returns the correction to flat below the
ceiling (`See ADR-0256` rules 1-2 — the ceiling is the applied tune's trusted
floor and arrives here as an argument, never derived); and the evidence a
proposed low-frequency BOOST should show to be admitted. A preference
tilt is Layer 4 and is never measured, so no target curve lives here.

The boost rule (`See ADR-0369`): a boost spends headroom, so it is admitted
on the room's own spatial evidence — a dip that persists across
positions, shaped like a room mode rather than an interference null (which EQ
cannot fill), within bounded headroom. One seat cannot establish persistence:
repeating one seat reduces random error but is no spatial survey. A gated
high-frequency interference registry cannot classify a low-frequency room
null. A boost that is not admitted is reported, not refused (`See ADR-0461`).

Nothing here reads a file, knows what a candidate is, or decides policy: a
caller supplies the median, the spread and the ceiling, and gets arrays and
findings back.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

import numpy as np

from jasper.audio_measurement.evidence_reasons import REASON_TOO_FEW_POSITIONS
from jasper.audio_measurement.room_boundary import ROOM_FLOOR_HZ

__all__ = [
    "ROOM_FLOOR_HZ",
    "ROOM_BOOST_DEPTH_AGREEMENT_DB",
    "ROOM_BOOST_MAX_DIP_DB",
    "ROOM_BOOST_MIN_DIP_DB",
    "ROOM_BOOST_MIN_POSITIONS",
    "ROOM_BOOST_MIN_WIDTH_OCTAVES",
    "ROOM_BOOST_PRESENCE_MIN_FRACTION",
    "ROOM_MAX_CUT_DB",
    "ROOM_MAX_FILTERS_PER_SIDE",
    "ROOM_MAX_FILTER_BOOST_DB",
    "ROOM_MAX_TOTAL_BOOST_DB",
    "ROOM_PEQ_Q_MAX",
    "ROOM_PEQ_Q_MIN",
    "ROOM_SPREAD_MIN_POSITIONS",
    "ROOM_TAPER_OCTAVES",
    "TOLERABLE_STD_DB",
    "BOOST_ADMISSION_BARS",
    "DIP_TOO_DEEP",
    "DIP_TOO_NARROW",
    "DIP_TOO_SHALLOW",
    "INSUFFICIENT_PRESENCE",
    "BoostAdmission",
    "admit_boost",
    "allowed_depth_db",
    "half_depth_run",
    "seats_present",
    "width_octaves",
    "boost_cap_db",
    "ceiling_taper",
    "cut_floor_db",
    "depth_fraction",
    "spatial_support",
]

#: The strategy's own cut floor, dB, which the spread scales per frequency.
ROOM_MAX_CUT_DB: float = -10.0

# A spatial spread needs at least two position samples.
ROOM_SPREAD_MIN_POSITIONS: int = 2

#: Q range for a room bell — ``design_peq``'s range, roughly one octave
#: wide down to 1/8 octave.
ROOM_PEQ_Q_MIN: float = 1.0
ROOM_PEQ_Q_MAX: float = 8.0

#: The cross-position sigma, dB, at or below which a bin keeps its whole cut
#: depth — the room layer's "medium repeatability" threshold. `See ADR-0256`.
TOLERABLE_STD_DB: float = 6.0

#: Guards the division for a bin whose positions agree exactly (sigma 0).
_SIGMA_EPSILON_DB: float = 1e-6

#: Span of the taper below the ceiling, in octaves (ADR-0256 rule 2).
ROOM_TAPER_OCTAVES: float = 1.0 / 3.0

# Boost admission: the module docstring's boost rule.
ROOM_BOOST_MIN_POSITIONS: int = 3
ROOM_BOOST_PRESENCE_MIN_FRACTION: float = 0.7
#: A position sees the dip when its own level sits at least this far below
#: flat, dB.
ROOM_BOOST_MIN_DIP_DB: float = 3.0
#: A position agrees on the depth when its deviation from the median is
#: within this, dB.
ROOM_BOOST_DEPTH_AGREEMENT_DB: float = 3.0
ROOM_BOOST_MIN_WIDTH_OCTAVES: float = 1.0 / 6.0
#: Deeper than this is an interference null, which EQ cannot fill.
ROOM_BOOST_MAX_DIP_DB: float = 10.0
ROOM_MAX_FILTER_BOOST_DB: float = 6.0
ROOM_MAX_TOTAL_BOOST_DB: float = 6.0
ROOM_MAX_FILTERS_PER_SIDE: int = 8


def spatial_support(n_positions: int) -> dict[str, Any]:
    sufficient = n_positions >= ROOM_SPREAD_MIN_POSITIONS
    return {
        "n_positions": n_positions,
        "sufficient": sufficient,
        "reason": "" if sufficient else REASON_TOO_FEW_POSITIONS,
    }


def depth_fraction(std_db: Any) -> np.ndarray:
    """The fraction of a strategy's cut depth this spread supports, in [0, 1].

    ``min(1, TOLERABLE_STD_DB / max(sigma, eps))``, elementwise. Exactly
    ``1.0`` at or below the tolerance, so an ordinary room's allowed depth is
    bit-identical to the strategy's own scalar. Unknown spread (``None``)
    earns only the symmetric boost envelope. Always an ``ndarray``,
    including 0-d for a scalar input.
    """
    if std_db is None:
        return np.asarray(ROOM_MAX_FILTER_BOOST_DB / abs(ROOM_MAX_CUT_DB), dtype=np.float64)
    sigma = np.asarray(std_db, dtype=np.float64)
    return np.asarray(
        np.minimum(1.0, TOLERABLE_STD_DB / np.maximum(sigma, _SIGMA_EPSILON_DB)),
        dtype=np.float64,
    )


def allowed_depth_db(
    std_db: Any,
    *,
    base_max_cut_db: float = ROOM_MAX_CUT_DB,
) -> np.ndarray:
    """Cut floor in dB; ``std_db=None`` uses the boost cap or the shallower caller base."""
    return np.asarray(
        max(base_max_cut_db, -ROOM_MAX_FILTER_BOOST_DB) if std_db is None
        else base_max_cut_db * depth_fraction(std_db),
        dtype=np.float64,
    )


def taper_knee_hz(ceiling_hz: float) -> float:
    return float(ceiling_hz) / 2.0 ** ROOM_TAPER_OCTAVES


def ceiling_taper(freqs_hz: Any, ceiling_hz: float) -> np.ndarray:
    """Log-frequency taper from the knee to zero at the ceiling (ADR-0256)."""
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    knee_hz = taper_knee_hz(ceiling_hz)
    # A non-positive frequency has no log; it sits below the knee either way.
    safe = np.where(freqs > 0.0, freqs, knee_hz)
    fraction = 1.0 - np.log2(safe / knee_hz) / ROOM_TAPER_OCTAVES
    return np.asarray(np.clip(fraction, 0.0, 1.0), dtype=np.float64)


def cut_floor_db(
    spread_db: Any,
    freqs_hz: Any,
    ceiling_hz: float,
    *,
    base_max_cut_db: float = ROOM_MAX_CUT_DB,
) -> np.ndarray:
    """Tapered cut floor in dB; ``spread_db=None`` caps its magnitude at the boost envelope."""
    return np.asarray(
        allowed_depth_db(spread_db, base_max_cut_db=base_max_cut_db)
        * ceiling_taper(freqs_hz, ceiling_hz),
        dtype=np.float64,
    )


def boost_cap_db(freqs_hz: Any, ceiling_hz: float) -> np.ndarray:
    """The per-bin boost ceiling, dB, non-negative: the cap times the taper."""
    return np.asarray(
        ROOM_MAX_FILTER_BOOST_DB * ceiling_taper(freqs_hz, ceiling_hz),
        dtype=np.float64,
    )


@dataclass(frozen=True)
class BoostAdmission:
    """What the spatial evidence says about one proposed boost frequency.

    ``db`` is the median at the evaluated bin against its 0 dB (a dip is
    negative), ``width_octaves`` the dip's half-depth width. ``reason`` is ``""``
    when admitted and otherwise one of ``too_few_positions``,
    ``insufficient_presence``, ``dip_too_shallow``, ``dip_too_deep``,
    ``dip_too_narrow``.
    """

    freq_hz: float
    evaluated_at_hz: float
    n_positions: int
    n_present: int
    presence_fraction: float
    db: float
    width_octaves: float
    admitted: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe record of the finding."""
        return dataclasses.asdict(self)


DIP_TOO_SHALLOW = "dip_too_shallow"
DIP_TOO_DEEP = "dip_too_deep"
DIP_TOO_NARROW = "dip_too_narrow"
INSUFFICIENT_PRESENCE = "insufficient_presence"

#: Each miss ``reason``: the finding field it reads, its threshold, and the unit.
BOOST_ADMISSION_BARS: dict[str, tuple[str, float, str]] = {
    REASON_TOO_FEW_POSITIONS: ("n_positions", ROOM_BOOST_MIN_POSITIONS, "positions"),
    DIP_TOO_SHALLOW: ("db", -ROOM_BOOST_MIN_DIP_DB, "dB"),
    DIP_TOO_DEEP: ("db", -ROOM_BOOST_MAX_DIP_DB, "dB"),
    DIP_TOO_NARROW: ("width_octaves", ROOM_BOOST_MIN_WIDTH_OCTAVES, "octaves"),
    INSUFFICIENT_PRESENCE: ("presence_fraction", ROOM_BOOST_PRESENCE_MIN_FRACTION, "fraction"),
}


def _miss_reason(
    *,
    n_positions: int,
    db: float,
    width_octaves: float,
    presence_fraction: float,
) -> str:
    # Negated `>=`/`<=` rather than `<`/`>`: a non-finite measurement must
    # miss at the first check it cannot satisfy, never fall through admitted.
    if n_positions < ROOM_BOOST_MIN_POSITIONS:
        return REASON_TOO_FEW_POSITIONS
    if not db <= -ROOM_BOOST_MIN_DIP_DB:
        return DIP_TOO_SHALLOW
    if not db >= -ROOM_BOOST_MAX_DIP_DB:
        return DIP_TOO_DEEP
    if not width_octaves >= ROOM_BOOST_MIN_WIDTH_OCTAVES:
        return DIP_TOO_NARROW
    if not presence_fraction >= ROOM_BOOST_PRESENCE_MIN_FRACTION:
        return INSUFFICIENT_PRESENCE
    return ""


def _finding(
    *,
    freq_hz: float,
    evaluated_at_hz: float,
    n_positions: int,
    n_present: int,
    db: float,
    width_octaves: float,
) -> BoostAdmission:
    presence = float(n_present) / n_positions if n_positions > 0 else 0.0
    reason = _miss_reason(
        n_positions=n_positions,
        db=db,
        width_octaves=width_octaves,
        presence_fraction=presence,
    )
    return BoostAdmission(
        freq_hz=freq_hz,
        evaluated_at_hz=evaluated_at_hz,
        n_positions=n_positions,
        n_present=n_present,
        presence_fraction=presence,
        db=db,
        width_octaves=width_octaves,
        admitted=not reason,
        reason=reason,
    )


def admit_boost(
    freq_hz: float,
    *,
    freqs_hz: Any,
    median_db: Any,
    deviations_db: Any,
    n_positions: int,
) -> BoostAdmission:
    """Whether the cloud's evidence admits a boost at ``freq_hz``.

    ``deviations_db`` is positions x bins, each row a position's deviation
    FROM ``median_db`` on the ``freqs_hz`` grid. A bin is judged by the dip
    that holds it: the run of bins at or below ``-ROOM_BOOST_MIN_DIP_DB``
    around the nearest grid bin, evaluated at its bottom, so a null's flank
    shares the null's verdict. Misses are ordered: enough positions, then a dip deep
    enough to matter and shallow enough to be a mode rather than a null, then
    wide enough for a Q <= 8 bell, then present at enough positions. Never
    raises: an unusable input is an un-admitted finding with a reason.
    """
    freqs = np.asarray(freqs_hz, dtype=np.float64)
    median = np.asarray(median_db, dtype=np.float64)
    deviations = np.asarray(deviations_db, dtype=np.float64)
    positions = int(n_positions)
    requested = float(freq_hz)

    if (
        freqs.ndim != 1
        or freqs.size == 0
        or median.shape != freqs.shape
        or deviations.shape != (positions, freqs.size)
        or not np.isfinite(requested)
    ):
        return _finding(
            freq_hz=requested,
            evaluated_at_hz=requested,
            n_positions=positions,
            n_present=0,
            db=0.0,
            width_octaves=0.0,
        )

    index = int(np.argmin(np.abs(freqs - requested)))
    if median[index] <= -ROOM_BOOST_MIN_DIP_DB:
        low, high = _run(median <= -ROOM_BOOST_MIN_DIP_DB, index)
        index = low + int(np.argmin(median[low:high + 1]))
    return _finding(
        freq_hz=requested,
        evaluated_at_hz=float(freqs[index]),
        n_positions=positions,
        n_present=seats_present(median, deviations, index),
        db=float(median[index]),
        width_octaves=width_octaves(freqs, median, index),
    )


def seats_present(median_db: np.ndarray, deviations_db: np.ndarray, index: int) -> int:
    """The positions that show the median's feature at bin ``index``: their own level at least
    ``ROOM_BOOST_MIN_DIP_DB`` from 0 dB on the median's side (a dip below, a peak above), and within
    ``ROOM_BOOST_DEPTH_AGREEMENT_DB`` of the median. ``deviations_db`` is positions x bins, FROM ``median_db``."""
    at_bin = deviations_db[:, index]
    level = median_db[index] + at_bin
    seen = level >= ROOM_BOOST_MIN_DIP_DB if median_db[index] > 0.0 else level <= -ROOM_BOOST_MIN_DIP_DB
    return int(np.count_nonzero(seen & (np.abs(at_bin) <= ROOM_BOOST_DEPTH_AGREEMENT_DB)))


def half_depth_run(median_db: np.ndarray, index: int) -> tuple[int, int]:
    """The first and last bin of the run around bin ``index`` at least half as far from 0 dB as it is, on its
    side (a dip below, a peak above)."""
    value = median_db[index]
    return _run(median_db >= value / 2.0 if value > 0.0 else median_db <= value / 2.0, index)


def _run(inside: np.ndarray, index: int) -> tuple[int, int]:
    """The first and last bin of the contiguous ``inside`` run that holds bin ``index``."""
    low = high = index
    while low > 0 and inside[low - 1]:
        low -= 1
    while high < inside.size - 1 and inside[high + 1]:
        high += 1
    return low, high


def width_octaves(freqs_hz: np.ndarray, median_db: np.ndarray, index: int) -> float:
    """The half-depth width of the median's feature at bin ``index``, octaves; one bin is 0."""
    low, high = half_depth_run(median_db, index)
    return float(np.log2(freqs_hz[high] / freqs_hz[low])) if freqs_hz[low] > 0.0 else 0.0
