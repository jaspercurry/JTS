# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Capture-quality thresholds, and the words they are reported in."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

#: How much a reported READING can be trusted: a measured number, or a
#: classifier's verdict about one.
TrustLevel = Literal["high", "medium", "low"]

#: The no-evidence slot beside :data:`TrustLevel`. Deliberately not a member of
#: it: "we did not measure this" is not a low reading.
TRUST_UNAVAILABLE = "unavailable"

# ``snr_policy``'s per-band ``ok``/``reduced``/``insufficient``/``unknown`` rank is
# deliberately NOT in this vocabulary: that is a REFUSAL, scoped per decision class. Do not
# unify it into :data:`TrustLevel`.


@dataclass(frozen=True)
class QualityModel:
    """``dbfs_floor`` is substituted for silence and non-finite input. ``clip_abs_threshold``
    is the absolute sample magnitude counted as "at full scale".

    ``alignment_snr_ok_db`` is the overlap-band SNR at/above which a polarity/delay decision
    is trusted: higher than ``snr_ok_db`` because a null of depth D is provably that deep only
    with roughly D + 10 dB of SNR ("Level control and SNR" in
    docs/active-crossover-information-design.md).
    """

    dbfs_floor: float = -120.0
    clip_abs_threshold: float = 0.999

    peak_too_low_dbfs: float = -45.0

    snr_ok_db: float = 25.0
    snr_warn_db: float = 20.0

    alignment_snr_ok_db: float = 35.0


DRIVER = QualityModel()
