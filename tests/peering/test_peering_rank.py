# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import itertools

import pytest

from jasper.peering.rank import CONFIDENCE_STEP, WakeReport, rank


def _r(
    peer_id: str,
    *,
    score: float = 0.5,
    snr_db: float | None = 15.0,
    rms_dbfs: float | None = -20.0,
    primary: bool = False,
    can_serve: bool = True,
) -> WakeReport:
    return WakeReport(
        peer_id=peer_id,
        score=score,
        snr_db=snr_db,
        rms_dbfs=rms_dbfs,
        primary=primary,
        can_serve=can_serve,
    )


# ---------- determinism ----------


def test_rank_is_deterministic_with_same_input():
    """Same input set → same winner, every time. This is the load-
    bearing safety property: peers don't need to agree explicitly,
    they just need to agree implicitly via this function."""
    reports = [
        _r("alice", score=0.7, primary=False),
        _r("bob",   score=0.85, primary=False),
        _r("carol", score=0.65, primary=True),
    ]
    winners = {rank(reports) for _ in range(50)}
    assert winners == {"bob"}


def test_rank_independent_of_input_order():
    """Critical: peers may receive WAKE messages in different orders
    due to multicast/scheduling jitter, but they must all pick the
    same winner."""
    reports = [
        _r("alice", score=0.7),
        _r("bob",   score=0.85),
        _r("carol", score=0.65),
    ]
    w1 = rank(reports)
    w2 = rank(list(reversed(reports)))
    w3 = rank(reports[1:] + reports[:1])
    assert w1 == w2 == w3 == "bob"


@pytest.mark.parametrize(("field", "values"), (
    ("score", (0.80, 0.76, 0.72)),
    ("snr_db", (20.0, 18.0, 16.0)),
))
def test_the_best_report_wins_in_every_set_that_holds_it(field, values):
    """ADR-0531: a lost or late report gives each peer another set. The best peer
    must name itself in its own set, else nobody answers."""
    reports = [
        _r(name, **{field: value, "rms_dbfs": rms})
        for name, value, rms in zip("abc", values, (-40.0, -30.0, -20.0), strict=True)
    ]
    best = rank(reports)
    for size in (1, 2):
        for heard in itertools.combinations(reports, size):
            if best in {r.peer_id for r in heard}:
                assert rank(list(heard)) == best


def test_empty_input_raises():
    """A bug-catching guard — empty arbitration shouldn't silently
    pick a default."""
    with pytest.raises(ValueError):
        rank([])


@pytest.mark.parametrize(
    ("reports", "winner"),
    [
        # A high-confidence peer that can't serve loses to a lower-confidence
        # peer that can — otherwise we'd silently route to a dead-end.
        pytest.param(
            [
                _r("alice", score=0.95, can_serve=False),
                _r("bob", score=0.50, can_serve=True),
            ],
            "bob",
            id="can_serve_beats_higher_confidence_that_cant",
        ),
        # If nobody can serve, pick the highest-confidence peer so exactly ONE
        # peer plays the failure cue rather than all of them.
        pytest.param(
            [
                _r("alice", score=0.95, can_serve=False),
                _r("bob", score=0.50, can_serve=False),
            ],
            "alice",
            id="all_cant_serve_picks_best_anyway",
        ),
        pytest.param(
            [_r("alice", score=0.95), _r("bob", score=0.50)],
            "alice",
            id="confidence_breaks_clear_cases",
        ),
        # 0.80 and 0.81 are in one confidence step, so SNR wins.
        pytest.param(
            [
                _r("alice", score=0.80, snr_db=20.0),
                _r("bob", score=0.81, snr_db=10.0),  # ~tied; lower SNR
            ],
            "alice",
            id="snr_breaks_near_ties",
        ),
        # A higher confidence step means SNR is ignored entirely.
        pytest.param(
            [
                _r("alice", score=0.50, snr_db=30.0),
                _r("bob", score=0.90, snr_db=5.0),
            ],
            "bob",
            id="confidence_beats_snr_when_gap_is_clear",
        ),
        pytest.param(
            [
                _r("alice", score=0.85, primary=False),
                _r("bob", score=0.83, primary=True),
            ],
            "bob",
            id="primary_wins_near_tie",
        ),
        pytest.param(
            [
                _r("alice", score=0.95, primary=False),
                _r("bob", score=0.60, primary=True),
            ],
            "alice",
            id="primary_doesnt_override_clear_winner",
        ),
        # When every signal is identical, the lowest peer_id wins — the final
        # deterministic tiebreaker that makes the P2P design work without
        # consensus.
        pytest.param(
            [
                _r("zzz", score=0.80),
                _r("aaa", score=0.80),
                _r("mmm", score=0.80),
            ],
            "aaa",
            id="lowest_peer_id_wins_full_tie",
        ),
        # Missing SNR shouldn't crash the sort key or change determinism.
        pytest.param(
            [
                _r("zzz", score=0.80, snr_db=None, rms_dbfs=None),
                _r("aaa", score=0.80, snr_db=None, rms_dbfs=None),
            ],
            "aaa",
            id="lowest_peer_id_wins_with_missing_snr",
        ),
        # A misbehaving peer reporting score=1.5 shouldn't take down
        # arbitration — clamp to 1.0 and still rank.
        pytest.param(
            [_r("alice", score=1.5), _r("bob", score=0.9)],
            "alice",
            id="oob_score_clamped_not_raising",
        ),
        # An out-of-range negative score must not let the bad actor win
        # against a sane positive score.
        pytest.param(
            [_r("alice", score=-0.5), _r("bob", score=0.5)],
            "bob",
            id="negative_score_clamped_not_disruptive",
        ),
    ],
)
def test_rank_picks_the_expected_winner(reports, winner):
    assert rank(reports) == winner


def test_confidence_step_constant_value():
    """Document the step so a careless change is loud. 0.05 was picked
    to absorb openWakeWord's per-frame jitter on identical audio."""
    assert CONFIDENCE_STEP == 0.05
