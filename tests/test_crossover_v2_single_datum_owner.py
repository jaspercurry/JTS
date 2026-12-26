# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One measurement owns the level datum, and no threshold arbitrates it (#2609)."""

from __future__ import annotations

import inspect

import pytest

from jasper.active_speaker.crossover_v2 import intervention as iv

_ROLES = ("woofer", "tweeter")

# The terms of the incident round, derived from the four numbers in #2609: the raw
# tweeter trim -10.835, the overlap-band estimate -6.893, the committed -7.043 and the
# shift 2.878. The woofer set the shift, so its term equals the shift:
#     giveback_t = -7.043 + 2.878 + 6.893 = 2.728
#     tba_w      = 2.878 - 2.728          = 0.150
#     giveback_w = 2.878 - 0.150          = 2.728
_RAW_TRIM_DB = {"woofer": 0.0, "tweeter": -10.835}
_TRIM_BAND_AVERAGE_DB = {"woofer": 0.150, "tweeter": -6.893}
_GIVEBACK_DB = {"woofer": 2.728, "tweeter": 2.728}

_INCIDENT_COMMITTED_TWEETER_DB = -7.043
_MEASURED_TWEETER_DB = -10.8
# The owner's bar.
_INCIDENT_TOLERANCE_DB = 0.6


def _anchor(**overrides):
    kwargs = dict(
        roles=_ROLES,
        anchor_base_db=_RAW_TRIM_DB,
        giveback_db=_GIVEBACK_DB,
    )
    kwargs.update(overrides)
    return iv.anchor_trims(**kwargs)


def test_anchor_trims_takes_no_tolerance_and_no_disagreement():
    params = set(inspect.signature(iv.anchor_trims).parameters)
    assert params == {"roles", "anchor_base_db", "giveback_db"}
    for gone in ("tolerance_db", "disagreement_db", "has_frame",
                 "level_frame_offset_db"):
        assert gone not in params


def test_the_anchor_is_base_plus_giveback_and_nothing_else():
    anchored, shift = _anchor()
    unnormalized = {
        role: _RAW_TRIM_DB[role] + _GIVEBACK_DB[role] for role in _ROLES
    }
    expected_shift = max(0.0, max(unnormalized.values()))
    assert shift == pytest.approx(expected_shift)
    for role in _ROLES:
        assert anchored[role] == pytest.approx(unnormalized[role] - expected_shift)


def test_the_fixture_reproduces_the_incidents_own_committed_trim():
    """The terms above are derived, so prove them: the deleted rule gives
    the bad trim of the incident."""
    unnormalized = {
        role: _TRIM_BAND_AVERAGE_DB[role] + _GIVEBACK_DB[role] for role in _ROLES
    }
    shift = max(0.0, max(unnormalized.values()))
    committed = {r: v - shift for r, v in unnormalized.items()}
    assert shift == pytest.approx(2.878, abs=1e-3)
    assert committed["tweeter"] == pytest.approx(
        _INCIDENT_COMMITTED_TWEETER_DB, abs=1e-3
    )


def test_the_incident_round_commits_the_measured_tweeter_trim():
    anchored, _ = _anchor()
    assert anchored["tweeter"] == pytest.approx(
        _MEASURED_TWEETER_DB, abs=_INCIDENT_TOLERANCE_DB
    )
    assert abs(
        anchored["tweeter"] - _INCIDENT_COMMITTED_TWEETER_DB
    ) > _INCIDENT_TOLERANCE_DB


@pytest.mark.parametrize(
    "giveback",
    [
        {"woofer": 0.0, "tweeter": 0.0},
        {"woofer": 2.811, "tweeter": 6.717},
        # More give-back than attenuation on BOTH roles: only the normalize stops a boost.
        {"woofer": 40.0, "tweeter": 40.0},
    ],
)
def test_no_committed_trim_is_ever_a_boost(giveback):
    """Hearing safety: every trim is <= 0."""
    anchored, shift = _anchor(giveback_db=giveback)
    assert shift >= 0.0
    for role, value in anchored.items():
        assert value <= 0.0, f"{role} committed a boost: {value}"


def test_the_normalize_preserves_relative_placement_exactly():
    """The shift is the same for every role."""
    anchored, shift = _anchor()
    hot, hot_shift = _anchor(
        giveback_db={role: v + 12.0 for role, v in _GIVEBACK_DB.items()}
    )
    assert hot_shift == pytest.approx(shift + 12.0)
    spread = anchored["tweeter"] - anchored["woofer"]
    assert hot["tweeter"] - hot["woofer"] == pytest.approx(spread)
