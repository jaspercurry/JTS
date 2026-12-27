# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pure ranking function for multi-device wake arbitration.

Every peer runs ``rank()`` on the reports that reached it, so it must stay
pure, order-independent and free of I/O. The reports have one fixed order:
the peer with the best report names itself, whatever it did not hear. When no
peer can serve, one peer still wins and plays the failure cue. See ADR-0127
and ADR-0531.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


# Scores in one step are tied. 0.05 is wide enough to absorb the per-frame
# jitter openWakeWord shows on the same audio.
CONFIDENCE_STEP = 0.05

# 3 dB ≈ 2× power; below that, the SNR estimate's own noise dominates.
SNR_STEP_DB = 3.0


@dataclass(frozen=True, slots=True)
class WakeReport:
    """One peer's claim on a wake event."""

    peer_id: str
    score: float          # openWakeWord confidence, [0.0, 1.0]
    snr_db: float | None  # estimated SNR; None if not available
    rms_dbfs: float | None  # waveform RMS in dBFS; None if not available
    primary: bool         # JASPER_PEER_PRIMARY for this peer
    can_serve: bool       # True if this peer can open an LLM session right now

    def __post_init__(self) -> None:
        # A misbehaving peer must not corrupt the ranking with an out-of-range
        # score.
        score = max(0.0, min(1.0, float(self.score)))
        if score != self.score:
            object.__setattr__(self, "score", score)


def rank(reports: list[WakeReport]) -> str:
    """The winner's peer_id. Raises ValueError on empty input: the local peer
    always contributes its own report."""
    return min(reports, key=_order).peer_id


def _order(r: WakeReport) -> tuple:
    """The best report has the smallest key. Fixed steps, not a distance to the
    best report: a distance makes the order depend on which reports arrived."""
    return (
        not r.can_serve,
        -round(r.score / CONFIDENCE_STEP),
        not r.primary,
        # With ndigits, round() accepts an infinity.
        -round(_or_neg_inf(r.snr_db) / SNR_STEP_DB, 0),
        -_or_neg_inf(r.rms_dbfs),
        r.peer_id,
    )


def _or_neg_inf(value: float | None) -> float:
    return value if value is not None else -math.inf
