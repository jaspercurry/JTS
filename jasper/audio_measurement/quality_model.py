# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Parameterized capture-quality thresholds shared across tuning layers.

A :class:`QualityModel` holds one layer's gate as data; :data:`DRIVER` is the
profile every consumer reads.

This module also owns the WORDS those thresholds are reported in, so the
numbers and the vocabulary answering one question keep one owner.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

#: How much a reported READING can be trusted — a measured number, or a
#: classifier's verdict about one. ``medium`` is spelled in full.
TrustLevel = Literal["high", "medium", "low"]

#: The no-evidence slot beside :data:`TrustLevel`. Deliberately not a member of
#: it: "we did not measure this" is not a low reading.
TRUST_UNAVAILABLE = "unavailable"

# NOT in this vocabulary, deliberately: ``snr_policy``'s per-band
# ``ok``/``reduced``/``insufficient``/``unknown`` rank. That is a REFUSAL — it
# carries a ``shortfall_db`` and is scoped per decision class, so the same
# capture is magnitude-``ok`` and alignment-``insufficient``. Do not unify it
# into :data:`TrustLevel`.


@dataclass(frozen=True)
class QualityModel:
    """One tuning layer's capture-quality + verdict thresholds.

    Structural (shared digital-full-scale facts, not per-layer tuning):
      dbfs_floor: dBFS substituted for silence / non-finite input so a deep
        null does not log as ``-inf``.
      clip_abs_threshold: absolute sample magnitude counted as "at full scale".

    Capture-quality gate:
      peak_too_low_dbfs: capture peak below this warns of poor SNR.

    SNR trust (read by the acoustic-quality report builder):
      snr_ok_db: at/above this the capture SNR is "high" confidence.
      snr_warn_db: below this it is "low"; between the two, "medium".

    Alignment SNR trust (read by :mod:`~jasper.audio_measurement.snr_policy`
    for null/alignment decisions; see "Level control and SNR" in
    docs/active-crossover-information-design.md):
      alignment_snr_ok_db: overlap-band SNR at/above which a polarity/delay
        decision is trusted. Higher than snr_ok_db because a null of depth D is
        provably that deep only with roughly D + 10 dB of SNR.
    """

    # --- structural (shared) ---
    dbfs_floor: float = -120.0
    clip_abs_threshold: float = 0.999

    # --- capture-quality gate ---
    peak_too_low_dbfs: float = -45.0

    # --- SNR trust ---
    snr_ok_db: float = 25.0
    snr_warn_db: float = 20.0

    # --- alignment SNR trust ---
    alignment_snr_ok_db: float = 35.0


DRIVER = QualityModel()
