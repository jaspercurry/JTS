# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path

import numpy as np
import pytest

from jasper.active_speaker.drivers.envelope import DEFAULT_ENVELOPE_GRID_HZ
from jasper.active_speaker.rounds.verdicts import common_measured_band, round_verdicts
from jasper.active_speaker.drivers.round_fit import design_clouds
from jasper.audio_measurement.evidence_reasons import REASON_TOO_FEW_POSITIONS
from jasper.audio_measurement.response.interference_nulls import feature_position_variance
from tests.measurement_session_fixtures import _one_way_preset


@pytest.fixture
def live_round():
    packet = json.loads((Path(__file__).parents[2] / "fixtures/round_d5dbe9ccdbd2.json").read_text())
    packet["manifest"]["preset"] = "speaker/mark"  # speaker/arm is retired (#2902)
    for fit in packet["fits"]:
        fit["boost_evidence"] = fit.pop("cloud")
    for group in packet["manifest"]["sets"]:  # each take as the join reads it: the curve is its record's
        for take in group["takes"]:
            take["curves"] = [{**curve, "window": "gated", "sample_db": curve["magnitude_db"]}] if (curve := take.pop("curve", None)) else []
    return packet


@pytest.mark.parametrize(
    "cv,count,total,gain,classification",
    [
        (2, 6, 6, 7, "source_fixed"), (5, 6, 6, -7, "unsure"),
        (10, 6, 6, 7, "position_variant"), (2, 6, 6, -7, "source_fixed"),
        (5, 3, 3, -7, REASON_TOO_FEW_POSITIONS), (2, 6, 10, 7, "source_fixed"),
    ],
)
def test_feature_variance_direction(cv, count, total, gain, classification):
    offsets = np.linspace(-1, 1, count)
    centers = 1000 * (1 + cv / 100 * offsets / np.std(offsets, ddof=1))
    grid = np.geomspace(100, 10000, 1024)
    responses = []
    for center in np.r_[centers, np.repeat(1000, total - count)]:
        depth = gain if len(responses) < count else 1
        magnitude = -depth * np.exp(-0.5 * (np.log2(grid / center) / 0.03) ** 2)
        magnitude -= 2 * gain * np.exp(-0.5 * (np.log2(grid / 1450) / 0.015) ** 2)
        responses.append((grid, magnitude))
    feature = feature_position_variance(responses, freq_hz=1000, q=2, gain_db=gain, positions_total=total)
    assert feature == {"cv_percent": pytest.approx(cv, abs=0.005), "positions_deep": count, "positions_total": total,
                       "classification": classification, "frequencies_hz": pytest.approx(centers, abs=0.05)}


def _curve(band_hz, floor_hz):
    return {"curves": [{"role": "woofer", "window": "gated", "freqs_hz": [100.0, 20000.0],
                        "magnitude_db": [0.0, 0.0], "sample_db": [0.0, 0.0],
                        "band_hz": band_hz, "validity_floor_hz": floor_hz}]}


def test_common_measured_band_is_the_narrowest_shared_span():
    takes = [_curve([200.0, 12000.0], 200.0), _curve([300.0, 9000.0], 300.0)]
    assert common_measured_band(takes, "woofer") == [300.0, 9000.0]


def test_common_measured_band_is_none_without_any_measured_curve():
    assert common_measured_band([{"curves": []}, _curve([200.0, 12000.0], 200.0)], "tweeter") is None


@pytest.mark.parametrize("residual,gap,marks", [(0.5, 10, 2), (1.5, 0, 2), (1.0, -10, 4), (None, 10, 2), (0.5, None, 1)])
def test_round_verdict_numbers(live_round, residual, gap, marks):
    pose = {"kind": "bearing", "azimuth_deg": 0, "elevation_deg": 0}
    groups = []
    for role, band, level in (
        ("woofer", [150, 4000], gap),
        ("tweeter", [1600, 20000], 0),
    ):
        curve = {
            "role": role,
            "window": "gated",
            "freqs_hz": [100, 1600, 2400, 4000, 20000],
            "magnitude_db": [100, level, level, level, -100],
            "sample_db": [100, level, level, level, -100],
            "band_hz": band,
        }
        take = {
            "take_id": role,
            "role": role,
            "pose": pose,
            "selected": True,
            "phase": "measure",
            "curves": [curve],
            "fault": None,
            "trusted_floor_hz": 500,
            "captured_at": "2026-09-29T12:00:00Z",
        }
        groups.append(
            {
                "set_id": role,
                "capture_basis": {"candidate_id": "base", "role": role},
                "takes": [
                    take,
                    {**take, "take_id": "rejected", "selected": False},
                    *[{**take, "take_id": f"older-{i}", "captured_at": f"2026-09-29T11:00:0{i}Z",
                       "curves": [{**curve, "magnitude_db": [100, level + i, level + i, level + i, -100]}]}
                      for i in range(1, marks) if level is not None],
                ],
            }
        )
    groups.append(
        {
            "set_id": "other",
            "capture_basis": {"candidate_id": "other", "role": "woofer"},
            "takes": [groups[0]["takes"][0]],
        }
    )
    manifest = {"preset": "speaker", "sets": groups}
    sources = live_round["sources"]
    sources["applied_profile"]["recomposition_snapshot"]["preset"]["crossover_regions"][0]["fc_hz"] = 2400
    packet = {
        "fits": [
            {
                "set_id": "woofer", "take_id": "woofer", "role": "woofer", "pose": pose,
                "residual_rms_db": residual,
                "fit_band_hz": [1600, 4000],
                "boost_evidence": {
                    "design_poses": 0,
                    "band_spread": [
                        {
                            "center_hz": 2000,
                            "f_lo": 1414,
                            "f_hi": 2828,
                            "sigma_db": 0.4,
                            "max_sigma_db": 0.6,
                        },
                    ],
                },
            }
        ],
    }
    packet["verdicts"] = round_verdicts(
        packet,
        manifest=manifest,
        clouds={},
        sources=sources,
    )
    fit, = packet["fits"]
    verdict = fit["verdict"]
    spread = marks - 1 if marks >= 2 else None
    assert verdict["repeat_spread_db"] == spread
    assert verdict["n_pairs"] == marks * (marks - 1) // 2
    assert verdict["repeat_basis"] == ("mark_pairs_max_rms" if spread is not None else "no_mark_pairs")
    assert verdict["residual_within_repeat_spread"] is (
        residual <= spread if spread is not None and residual is not None else None
    )
    assert verdict["reason"] == (
        "no_mark_pairs" if spread is None else "fit_residual_unavailable"
        if residual is None
        else None
    )
    assert fit["crossover_band_spread"] == {"2000 Hz": fit["boost_evidence"]["band_spread"][0]}
    (ceiling,) = packet["verdicts"]
    assert ceiling["branch_gap_db"] == (abs(gap) if gap is not None else None)
    assert ceiling["louder_role"] == (("woofer" if gap > 0 else "tweeter") if gap else None)
    assert ceiling["null_ceiling_db"] == (
        pytest.approx(3.302, abs=0.001) if gap else None
    )
    assert ceiling["reason"] == ("branch_response_unavailable" if gap is None else None if gap else "equal_branch_levels")
    assert ceiling["band_hz"] == (None if gap is None else [1600, 4000])
    assert ceiling["take_ids"] == ["woofer", "tweeter"]
    json.dumps(packet, allow_nan=False)


@pytest.mark.parametrize("change", [
    {"selected": False}, {"phase": "verify"},
    {"pose": {"kind": "seat", "azimuth_deg": 0, "elevation_deg": 0}},
    {"pose": {"kind": "bearing", "azimuth_deg": 20, "elevation_deg": 0}},
    {"pose": {"kind": "bearing", "azimuth_deg": 0, "elevation_deg": 10}},
    {"pose": {"kind": "bearing", "azimuth_deg": 0, "elevation_deg": 0, "distance_m": 2}},
    {"pose_index": 2}, {"run_id": "returned"}, {"set_id": "other"},
])
def test_mark_pairs_use_only_the_same_driver_set_and_held_pose(change):
    grid = DEFAULT_ENVELOPE_GRID_HZ[49:54]
    curve = {"role": "woofer", "window": "gated", "freqs_hz": grid.tolist(), "magnitude_db": [0] * 5,
             "sample_db": [0] * 5}
    take = {"take_id": "a", "phase": "measure", "selected": True,
            "pose": {"kind": "bearing", "azimuth_deg": 0, "elevation_deg": 0}, "pose_index": 0, "run_id": "held", "curves": [curve]}
    other = {**take, "take_id": "unrelated", "curves": [{**curve, "magnitude_db": [100] * 5}], **change}
    group = {"set_id": "woofer", "capture_basis": {"role": "woofer"}, "takes": [take,
             {**take, "take_id": "b", "curves": [{**curve, "magnitude_db": [100, 3, -4, 0, 100]}]}]}
    manifest = {"sets": [group]}
    if "set_id" in change:
        manifest["sets"].append({**group, "set_id": "other", "takes": [other]})
    else:
        group["takes"].append(other)
    fit = {"set_id": "woofer", "role": "woofer", "fit_band_hz": [grid[1], grid[-2]], "residual_rms_db": 3}
    round_verdicts({"fits": [fit]}, manifest=manifest, clouds={}, sources={})
    assert fit["verdict"] == {"repeat_spread_db": pytest.approx((25 / 3) ** 0.5), "n_pairs": 1,
                              "repeat_basis": "mark_pairs_max_rms", "residual_within_repeat_spread": False, "reason": None}


@pytest.mark.parametrize("marks,curve_change,band,reason", [
    (0, {}, [500, 2000], "no_mark_pairs"), (1, {}, [500, 2000], "no_mark_pairs"),
    (3, {"magnitude_db": None}, [500, 2000], "mark_response_unavailable"),
    (3, {"trusted_floor_hz": None, "validity_floor_hz": 800}, [500, 2000], "mark_fit_band_unavailable"),
    (3, {}, None, "fit_band_unavailable"),
])
def test_missing_mark_evidence_is_disclosed(marks, curve_change, band, reason):
    takes = [{"take_id": str(i), "selected": True, "phase": "measure",
              "pose": {"kind": "bearing", "azimuth_deg": 0, "elevation_deg": 0}, "pose_index": 0,
              "curves": [{"role": "woofer", "window": "gated", "freqs_hz": [500, 1000, 2000], "magnitude_db": [i] * 3,
                          "sample_db": [i] * 3,
                          **(curve_change if i == marks - 1 else {})}]} for i in range(marks)]
    fit = {"set_id": "woofer", "role": "woofer", "fit_band_hz": band, "residual_rms_db": 1}
    round_verdicts({"fits": [fit]}, manifest={"sets": [{"set_id": "woofer", "capture_basis": {"role": "woofer"},
                                                        "takes": takes}]},
                   clouds={}, sources={})
    assert fit["verdict"] == {"repeat_spread_db": None, "n_pairs": marks * (marks - 1) // 2,
                              "repeat_basis": "no_mark_pairs" if marks < 2 else "mark_pairs_max_rms",
                              "residual_within_repeat_spread": None, "reason": reason}


@pytest.mark.parametrize("band_lo,contains_crossover", [(1615.118381017347, True), (2500.01, False)])
def test_live_round_verdicts(live_round, band_lo, contains_crossover):
    fixture = live_round
    manifest, sources = fixture["manifest"], fixture["sources"]
    sources["candidate"] = {"source_preset": {"crossover_regions": [
        {**sources["applied_profile"]["recomposition_snapshot"]["preset"]["crossover_regions"][0], "fc_hz": 8000},
    ]}}
    clouds = design_clouds(manifest)
    for fit in fixture["fits"]:
        fit["residual_rms_db"] = 2.4
        fit["boost_evidence"]["band_spread"][0]["f_lo"] = band_lo
    packet = {"fits": fixture["fits"]}
    packet["verdicts"] = round_verdicts(packet, manifest=manifest, sources=sources, clouds=clouds)
    assert len(packet["verdicts"]) == 3
    ceiling = packet["verdicts"][0]
    assert ceiling["pose"]["azimuth_deg"] == 0
    assert ceiling["take_ids"] == ["wired-dd7bfccfb97c6d66_take_0003"] * 2
    assert (ceiling["branch_gap_db"], ceiling["null_ceiling_db"]) == pytest.approx((13.060389458919104, 2.1839927942315023))
    assert ceiling["louder_role"] == "tweeter"
    assert ceiling["band_hz"] == [1600, 4000]
    assert ceiling["capture_graph"] == manifest["sets"][2]["capture_basis"]["graph_fingerprint"]
    for fit in packet["fits"]:
        expected = {"2000 Hz": fit["boost_evidence"]["band_spread"][0]} if contains_crossover else {}
        assert fit["crossover_band_spread"] == expected
        if fit["role"] != "tweeter":
            continue
        band, = fit["boost_evidence"]["band_spread"]
        assert (band["center_hz"], band["sigma_db"], band["max_sigma_db"]) == pytest.approx((2000, 0.815763999253154, 1.103016043550224))
        measured = next(band for band in clouds[fit["set_id"]].band_spread if band.center_hz == 2000)
        assert measured.sigma_db == pytest.approx(band["sigma_db"])
        assert len(fit["filters"]) == 2
        for feature, count, frequencies, cv in zip(fit["filters"], (0, 3), ([], [3937.0, 3935.1, 3936.9]), (None, 0.027)):
            assert feature["position_variance"] == {
                "positions_deep": count, "positions_total": 3, "cv_percent": pytest.approx(cv, abs=0.001) if cv else None,
                "frequencies_hz": pytest.approx(frequencies, abs=0.1), "classification": REASON_TOO_FEW_POSITIONS,
            }
    json.dumps(packet, allow_nan=False)


@pytest.mark.parametrize("profile", [None, {}, {"recomposition_snapshot": {"preset": {}}}, "passive"])
def test_no_applied_crossover_is_disclosed(live_round, profile):
    if profile == "passive":
        profile = {"recomposition_snapshot": {"preset": _one_way_preset().to_dict()}}
    sources = {"applied_profile": profile, "candidate": {"source_preset": live_round["sources"]["applied_profile"]["recomposition_snapshot"]["preset"]}}
    fits = [{**fit, "residual_rms_db": None} for fit in live_round["fits"]]
    assert round_verdicts({"fits": fits}, manifest=live_round["manifest"], sources=sources, clouds={}) == []
    assert all(fit["crossover_band_spread"] is None and fit["crossover_band_spread_reason"] == "no_applied_crossover" for fit in fits)
