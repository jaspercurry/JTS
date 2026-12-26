# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The recipe against physics it does not contain: a point source on a rigid sphere. See ADR-0479."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest
from scipy.special import eval_legendre, spherical_jn, spherical_yn

from jasper.active_speaker.graph.branch_chain import rear_stage_response
from jasper.active_speaker.tune.section_rules import BriefRefused
from jasper.active_speaker.graph.rear_stage import read_rear_calibration
from jasper.active_speaker.tune.rear_recipe import (
    REAR_BAND_TOP_LOW, REAR_CABINET_IS_A_TOWER, REAR_PATTERN_FACTOR_HELD,
    REAR_RECIPE_GEOMETRY_UNDECLARED, REAR_WALL_DIP_BELOW_BAND, MeasuredCabinet,
    rear_basis_changes, rear_recipe, rear_recipe_advice,
)
from jasper.audio_measurement.evidence_reasons import unavailable
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.audio_measurement.response.null_walk import DEFAULT_SOUND_SPEED_M_S as C

RATE = 48000


def sphere_pattern(f: np.ndarray, a: float, theta: float) -> np.ndarray:
    """Far-field pressure at ``theta`` of a point source at the front pole of a rigid sphere of
    radius ``a`` (exact series, e^{+jwt}, outgoing wave h_n^(2) = j_n - j y_n)."""
    ka = 2 * np.pi * np.asarray(f, float) * a / C
    out = np.zeros_like(ka, complex)
    for n in range(int(40 + 2 * ka.max())):
        dh = spherical_jn(n, ka, derivative=True) - 1j * spherical_yn(n, ka, derivative=True)
        out += (2 * n + 1) * (1j ** n) * eval_legendre(n, math.cos(theta)) / dh
    return out


def _geometry(**fields) -> DeclaredGeometry:
    return DeclaredGeometry(**{"speaker_height_m": 0.84, "mic_height_m": 0.84, "distance_m": 1.0, **fields})


_CABINET = _geometry(cabinet_width_m=0.20, cabinet_height_m=0.35, cabinet_depth_m=0.22, toe_in_degrees=0.0)


@pytest.mark.parametrize("r", [1.0, 0.87, 0.71, 0.5])
@pytest.mark.parametrize("path_m", [0.30, 0.36, 0.42, 0.50, 0.54])
def test_the_recipe_nulls_a_sphere_toward_its_aim_and_adds_the_woofers_below_the_hand_over(path_m, r):
    """A sphere's low-frequency path is 1.5 diameters, so radius path / 3 stands in for the cabinet.
    In the band the front beats the aimed null by 6 dB everywhere and 15 dB at the median, and the pair
    is never quieter on axis than one woofer; at half the hand-over the woofers add."""
    document = read_rear_calibration(rear_recipe(None, sides=None, sample_rate=RATE,
                                                 brief={"path_m": path_m, "r": r}), sample_rate=RATE)
    basis = document["basis"]
    a = path_m / 3

    def front_over(f: np.ndarray, theta: float) -> tuple[np.ndarray, np.ndarray]:
        rear, direct = rear_stage_response(document, f)
        pressure = (direct * sphere_pattern(f, a, theta) + rear * sphere_pattern(f, a, math.pi - theta))
        return pressure, sphere_pattern(f, a, 0.0)

    f = np.geomspace(1.25 * basis["handover_hz"], 0.9 * basis["top_hz"], 120)
    on_axis, one_woofer = front_over(f, 0.0)
    aimed, _ = front_over(f, math.pi - math.acos(r))
    ratio_db = 20 * np.log10(np.abs(on_axis) / np.abs(aimed))
    low, low_one = front_over(np.array([basis["handover_hz"] / 2]), 0.0)
    assert ratio_db.min() >= 6.0
    assert np.median(ratio_db) >= 15.0
    assert np.all(np.abs(on_axis) >= np.abs(one_woofer))
    assert 20 * np.log10(abs(low[0]) / abs(low_one[0])) >= 4.0


def test_a_bookshelf_cabinet_gets_its_document_from_five_numbers():
    """Path 0.426 m, top 335.5 Hz; the cancellation delay r x path / c is 59.61 samples at 48 kHz,
    so it rounds to 60 (1.25 ms)."""
    document = rear_recipe(_CABINET, sides=1, sample_rate=RATE)
    assert read_rear_calibration(document, sample_rate=RATE) == document
    q = 1 / math.sqrt(2)
    lr4 = [{"type": "BiquadCombo", "parameters": {"type": kind, "freq": freq, "order": 4}}
           for kind, freq in (("LinkwitzRileyLowpass", 100.0), ("LinkwitzRileyHighpass", 100.0),
                              ("LinkwitzRileyLowpass", 335.4851))]
    assert document == {
        "kind": "jts_rear_calibration", "schema": 2, "sample_rate_hz": RATE,
        "direct_allpass": [{"freq": 100.0, "q": q}, {"freq": 335.4851, "q": q}],
        "rear": {"bass": {"gain_db": 0.0, "inverted": False, "delay_ms": 0.0, "muted": False, "filters": lr4[:1]},
                 "cancellation": {"gain_db": 0.0, "inverted": True, "delay_ms": 1.25, "muted": False,
                                  "filters": lr4[1:]}},
        "rear_muted": False,
        "basis": {"source": "geometry", "cabinet_width_m": 0.2, "cabinet_height_m": 0.35, "cabinet_depth_m": 0.22,
                  "toe_in_degrees": 0.0, "seat_angle_degrees": 0.0, "sides": 1, "path_m": 0.426, "r": 1.0,
                  "handover_hz": 100.0, "top_hz": 335.4851, "level_db": 0.0, "overridden": []},
    }


@pytest.mark.parametrize("geometry, sides, brief, missing", [
    (_geometry(cabinet_height_m=0.35, cabinet_depth_m=0.22, toe_in_degrees=0.0), 1, {}, ["cabinet_width_m"]),
    (None, None, {}, ["cabinet_width_m", "cabinet_height_m", "cabinet_depth_m", "toe_in_degrees", "sides"]),
    (_geometry(cabinet_width_m=0.2), 2, {"path_m": 0.4}, ["toe_in_degrees"]),
])
def test_the_recipe_names_each_missing_input_instead_of_a_default(geometry, sides, brief, missing):
    assert rear_recipe(geometry, sides=sides, sample_rate=RATE, brief=brief) == unavailable(
        REAR_RECIPE_GEOMETRY_UNDECLARED, {"missing": missing})


def test_a_brief_overrides_each_computed_number():
    brief = {"handover_hz": 80.0, "top_hz": 300.0, "r": 0.8, "path_m": 0.4, "level_db": -1.5}
    document = rear_recipe(_CABINET, sides=2, sample_rate=RATE, brief=brief)
    bass, cancellation = document["rear"]["bass"], document["rear"]["cancellation"]
    assert [section["freq"] for section in document["direct_allpass"]] == [80.0, 300.0]
    assert [item["parameters"]["freq"] for item in bass["filters"] + cancellation["filters"]] == [80.0, 80.0, 300.0]
    assert (cancellation["gain_db"], cancellation["delay_ms"]) == (-1.5, round(0.8 * 0.4 / C * RATE) / 48)
    assert {key: document["basis"][key] for key in brief} == brief
    assert document["basis"]["overridden"] == sorted(brief)


@pytest.mark.parametrize("brief, field", [
    ({"spacing_m": 0.3}, "spacing_m"), ({"path_m": 0}, "path_m"), ({"handover_hz": -80.0}, "handover_hz"),
    ({"top_hz": 0.0}, "top_hz"), ({"r": "0.8"}, "r"), ({"level_db": True}, "level_db"),
    ({"r": float("nan")}, "r"), ({"path_m": float("inf")}, "path_m"),
])
def test_a_brief_of_the_wrong_shape_is_refused_naming_its_field(brief, field):
    with pytest.raises(BriefRefused) as refused:
        rear_recipe(_CABINET, sides=1, sample_rate=RATE, brief=brief)
    assert refused.value.field == field


@pytest.mark.parametrize("geometry, sides, back_wall_m, expected", [
    pytest.param(_CABINET, 1, 0.6, [], id="none"),
    # Gap 0.6 m and depth 0.22 m: c / (4 x 0.71) = 120.8 Hz, above 1.2 x 100 Hz.
    pytest.param(_CABINET, 1, 0.7, [(REAR_WALL_DIP_BELOW_BAND, {
        "cabinet_back_wall_m": 0.7, "move_closer_than_m": 0.605, "or_handover_hz": 88.2}, 105.9, 120.0, "Hz")],
        id="wall_dip"),
    pytest.param(_geometry(cabinet_width_m=0.2, cabinet_height_m=0.9, cabinet_depth_m=0.3, toe_in_degrees=0.0), 1,
                 None, [(REAR_CABINET_IS_A_TOWER, {"cabinet_width_m": 0.2}, 0.9, 0.4, "m"),
                        (REAR_BAND_TOP_LOW, {"path_m": 0.6303}, 226.7439, 250.0, "Hz")], id="tower_low_top"),
    pytest.param(_CABINET.__class__(**{**_CABINET.__dict__, "toe_in_degrees": -45.0}), 2, None,
                 [(REAR_PATTERN_FACTOR_HELD, {"toe_in_degrees": -45.0, "seat_angle_degrees": 30.0}, 0.2588, 0.5,
                   "ratio")], id="pattern_held"),
])
def test_the_advice_states_each_cost_with_its_numbers(geometry, sides, back_wall_m, expected):
    basis = rear_recipe(geometry, sides=sides, sample_rate=RATE)["basis"]
    assert [(one.code, dict(one.at), one.value, one.limit, one.unit)
            for one in rear_recipe_advice(basis, back_wall_m)] == expected


@pytest.mark.parametrize("brief, geometry, sides, changed", [
    (None, _CABINET, 1, []),
    (None, replace(_CABINET, cabinet_depth_m=0.22 + 1e-4), 1, []),
    (None, replace(_CABINET, toe_in_degrees=20.0), 1, [("toe_in_degrees", 0.0, 20.0)]),
    (None, replace(_CABINET, cabinet_height_m=0.40), 2, [("cabinet_height_m", 0.35, 0.40), ("sides", 1, 2)]),
    ({"r": 0.8}, replace(_CABINET, toe_in_degrees=20.0), 2, []),
    ({"path_m": 0.4}, replace(_CABINET, cabinet_width_m=0.30, toe_in_degrees=10.0), 1, [("toe_in_degrees", 0.0, 10.0)]),
    (None, replace(_CABINET, cabinet_width_m=0.30, toe_in_degrees=10.0), 1, "measured"),
    (None, replace(_CABINET, toe_in_degrees=20.0), 1, "hand-written"),
])
def test_a_changed_declared_input_names_itself_unless_the_brief_overrode_its_number(brief, geometry, sides, changed):
    measured = MeasuredCabinet("pair-round", 1.24, ((112.0, 141.0, -2.0),)) if changed == "measured" else None
    document = rear_recipe(_CABINET, sides=1, sample_rate=RATE, brief=brief, measured=measured)
    if changed == "measured":
        assert (document["basis"]["overridden"], document["basis"]["measured"]["used"]) == ([], ["path_m", "level_db"])
        changed = [("toe_in_degrees", 0.0, 10.0)]
    if changed == "hand-written":
        document, changed = {**document, "basis": {"source": "hand", "note": "by ear"}}, []
    assert [(row["field"], row["was"], row["now"]) for row in rear_basis_changes(document, geometry, sides)] == changed
