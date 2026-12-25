# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pure ranking function for multi-device wake arbitration.

Every peer runs ``rank()`` on the same reports and must pick the same winner,
so it must stay pure, order-independent and free of I/O. Tiers filter in
order: can serve, confidence band, primary flag, SNR band, RMS, lowest
peer_id. When no peer can serve, one peer still wins and plays the failure
cue. See ADR-0127.
"""
from __future__ import annotations

from dataclasses import dataclass


# Scores within this distance are tied. 0.05 is wide enough to absorb the
# per-frame jitter openWakeWord shows on the same audio.
CONFIDENCE_TIE_EPS = 0.05

# 3 dB ≈ 2× power; below that, the SNR estimate's own noise dominates.
SNR_TIE_EPS_DB = 3.0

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
    if not reports:
        raise ValueError("rank(): no reports to arbitrate")

    # Tier 1. If none can serve, exactly one peer still wins, to play the failure
    # cue.
    pool = [r for r in reports if r.can_serve] or list(reports)

    # Tier 2: confidence band.
    top_score = max(r.score for r in pool)
    pool = [r for r in pool if r.score >= top_score - CONFIDENCE_TIE_EPS]
    if len(pool) == 1:
        return pool[0].peer_id

    # Tier 3: one primary in the band wins; several restrict the later tiers to
    # themselves.
    primaries = [r for r in pool if r.primary]
    if len(primaries) == 1:
        return primaries[0].peer_id
    if len(primaries) > 1:
        pool = primaries

    # Tier 4: SNR band.
    snrs = [_snr_or_neg_inf(r) for r in pool]
    top_snr = max(snrs)
    pool = [
        r for r in pool
        if _snr_or_neg_inf(r) >= top_snr - SNR_TIE_EPS_DB
    ]
    if len(pool) == 1:
        return pool[0].peer_id

    # Tier 5: RMS, exact.
    rms = [_rms_or_neg_inf(r) for r in pool]
    top_rms = max(rms)
    pool = [r for r in pool if _rms_or_neg_inf(r) == top_rms]
    if len(pool) == 1:
        return pool[0].peer_id

    # Tier 6: lexicographic.
    return min(pool, key=lambda r: r.peer_id).peer_id


def _snr_or_neg_inf(r: WakeReport) -> float:
    return r.snr_db if r.snr_db is not None else float("-inf")


def _rms_or_neg_inf(r: WakeReport) -> float:
    return r.rms_dbfs if r.rms_dbfs is not None else float("-inf")
