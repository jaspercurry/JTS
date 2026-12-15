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


# Two confidence scores within this distance are treated as tied for
# purposes of the next-tier tiebreakers. 0.05 is wide enough to absorb
# the per-frame jitter openWakeWord shows on the same audio + tight
# enough that a clearly-better-positioned peer (gap > 0.05) wins
# outright.
CONFIDENCE_TIE_EPS = 0.05

# SNR gap (in dB) considered "close enough" for the RMS tiebreaker
# to kick in. 3 dB ≈ 2× power; below that, the SNR estimate's own
# noise dominates.
SNR_TIE_EPS_DB = 3.0

@dataclass(frozen=True, slots=True)
class WakeReport:
    """One peer's claim on a wake event.

    Immutable — these flow through the state machine as values, not
    as references that get mutated mid-arbitration.
    """

    peer_id: str
    score: float          # openWakeWord confidence, [0.0, 1.0]
    snr_db: float | None  # estimated SNR; None if not available
    rms_dbfs: float | None  # waveform RMS in dBFS; None if not available
    primary: bool         # JASPER_PEER_PRIMARY for this peer
    can_serve: bool       # True if this peer can open an LLM session right now

    def __post_init__(self) -> None:
        # Sanity: clamp out-of-range scores so a misbehaving peer can't
        # corrupt the ranking. Frozen dataclass → object.__setattr__.
        score = max(0.0, min(1.0, float(self.score)))
        if score != self.score:
            object.__setattr__(self, "score", score)


def rank(reports: list[WakeReport]) -> str:
    """Return the peer_id of the arbitration winner.

    Raises ValueError on empty input — empty arbitration is a bug at
    the caller (the local peer should always have contributed at
    least its own report).
    """
    if not reports:
        raise ValueError("rank(): no reports to arbitrate")

    # Tier 1: prefer servable peers. If none can serve, fall through
    # to the full pool so exactly one peer plays the failure cue.
    pool = [r for r in reports if r.can_serve] or list(reports)

    # Tier 2: confidence band (within eps of the top).
    top_score = max(r.score for r in pool)
    pool = [r for r in pool if r.score >= top_score - CONFIDENCE_TIE_EPS]
    if len(pool) == 1:
        return pool[0].peer_id

    # Tier 3: primary preference. If exactly one primary in the band,
    # it wins. If multiple primaries (rare — the user shouldn't mark
    # two), restrict subsequent tiers to the primaries.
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

    # Tier 5: RMS (exact, no eps — by now we're splitting hairs).
    rms = [_rms_or_neg_inf(r) for r in pool]
    top_rms = max(rms)
    pool = [r for r in pool if _rms_or_neg_inf(r) == top_rms]
    if len(pool) == 1:
        return pool[0].peer_id

    # Tier 6: deterministic final tiebreaker. Lexicographic peer_id.
    return min(pool, key=lambda r: r.peer_id).peer_id


def _snr_or_neg_inf(r: WakeReport) -> float:
    return r.snr_db if r.snr_db is not None else float("-inf")


def _rms_or_neg_inf(r: WakeReport) -> float:
    return r.rms_dbfs if r.rms_dbfs is not None else float("-inf")
