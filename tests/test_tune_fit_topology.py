# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit topology``: the first speaker round prices each crossover corner (ADR-0469)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.active_speaker.branch_chain import crossover_response_complex
from jasper.active_speaker.camilla_names import driver_baseline_gain_name, driver_delay_name
from jasper.active_speaker.crossover_section import CrossoverSection
from jasper.active_speaker.crossover_v2.corner_rank import (
    BankedPair, Corner, Timing, corner_row, model_error_db, moved, predicted_sum, tweeter_travel_db,
)
from jasper.active_speaker.crossover_v2.pose_curve import WINDOW_UNGATED, LateralPoseCurve, pose_curve_record
from jasper.active_speaker.crossover_v2.position_cycle import parse_curve_complex
from jasper.active_speaker.crossover_v2.prescription_document import DOCUMENT_KIND
from jasper.active_speaker.crossover_v2.summed_alignment import played_reference
from jasper.active_speaker.profile import SUPPORTED_LR_ORDERS
from jasper.audio_measurement.comparison_bands import overlap_band_hz
from jasper.audio_measurement.evidence_grid import evidence_bins
from jasper.cli import tune
from tests.active_speaker_fixtures import mono_output_topology
from tests.crossover_v2_fixtures import _preset
from tests.test_tune_walk import _first_speaker_round, _speaker

MEASURED = Corner(2000.0, 4)
BANDS = {"woofer": (40.0, 6000.0), "tweeter": (900.0, 20000.0)}
#: Each driver's own arrival, s: the tweeter sits 0.3 ms nearer the microphone.
ARRIVAL_S = {"woofer": 2.9e-3, "tweeter": 2.6e-3}
ANCHOR_US = -(ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"]) * 1e6
NATIVE = np.fft.rfftfreq(65536, 1 / 48000)[1:]
GRID = NATIVE[evidence_bins(NATIVE)]
TRIMS = (0.0, -3.0)


def _driver(freqs: np.ndarray, role: str) -> np.ndarray:
    """A driver's own response M, no crossover: a second-order roll-off at each end of its band."""
    lo, hi = BANDS[role]
    s = 1j * freqs
    return (s / lo) ** 2 / (1 + s / (0.7 * lo) + (s / lo) ** 2) / (1 + s / (0.7 * hi) + (s / hi) ** 2)


def _crossover(freqs: np.ndarray, corner: Corner, highpass: bool) -> np.ndarray:
    return crossover_response_complex(freqs, (CrossoverSection(corner.fc_hz, corner.order, highpass),))


def _curve(role: str, tf: np.ndarray, band: tuple[float, float]) -> dict[str, Any]:
    """One ungated curve record through the record's one serializer."""
    return {**pose_curve_record(LateralPoseCurve(role, GRID, tf, band)), "window": WINDOW_UNGATED,
            "validity_floor_hz": None, "repeat_curves": []}


def _banked(measured: Corner) -> dict[str, dict[str, Any]]:
    """Both drivers banked as MEASURE banks them, ``S = M·C_round`` with no protection filter, each phase referenced
    to its own arrival."""
    return {role: _curve(role, _driver(GRID, role) * _crossover(GRID, measured, role == "tweeter"), BANDS[role])
            for role in ("woofer", "tweeter")}


def _pair(measured: Corner) -> BankedPair:
    (w, wt, wb), (_, tt, tb) = (parse_curve_complex(record) for record in _banked(measured).values())
    return BankedPair(w, wt, tt, wb, tb)


def _truth(row: Corner, trims: tuple[float, float], delay_us: float, sign: int) -> np.ndarray:
    """The sum built directly from ``M·C_row``, both arrivals kept, the trims and the applied delay."""
    woofer = _driver(GRID, "woofer") * _crossover(GRID, row, False) * 10 ** (trims[0] / 20)
    lag_s = ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"] + delay_us * 1e-6
    tweeter = _driver(GRID, "tweeter") * _crossover(GRID, row, True) * 10 ** (trims[1] / 20) * np.exp(-2j * np.pi * GRID * lag_s)
    return woofer + sign * tweeter


def test_the_measured_corner_moves_no_curve():
    pair = _pair(MEASURED)

    for curve, highpass in ((pair.woofer, False), (pair.tweeter, True)):
        assert moved(pair.freqs_hz, curve, MEASURED, MEASURED, highpass=highpass) is curve
    assert tweeter_travel_db(pair.freqs_hz, MEASURED, MEASURED) == 0.0


@pytest.mark.parametrize("measured", [MEASURED, Corner(2520.0, 2)])
@pytest.mark.parametrize("order", sorted(SUPPORTED_LR_ORDERS))
@pytest.mark.parametrize("fc_hz", [1260.0, 2000.0, 3175.0])
def test_a_row_is_the_sum_measured_at_its_own_corner(measured, fc_hz, order):
    """Synthetic truth: two drivers with different arrivals, banked at the round's corner (which need not be the
    base's); the row equals the sum built directly from ``M·C_row`` within 0.05 dB over the overlap band."""
    pair, row = _pair(measured), Corner(fc_hz, order)
    timing = Timing(40.0, -1, ANCHOR_US)

    predicted = predicted_sum(pair, measured, row, TRIMS, timing, timing.sign)

    lo, hi = overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=BANDS["tweeter"][0], woofer_sweep_hi_hz=BANDS["woofer"][1])
    band = (GRID >= lo) & (GRID <= hi)
    truth = _truth(row, TRIMS, timing.delay_us, timing.sign)
    assert np.abs(20 * np.log10(np.abs(predicted[band]) / np.abs(truth[band]))).max() < 0.05


def _played_graph(trims: tuple[float, float], delay_us: float, *, inverted: bool) -> dict[str, Any]:
    """A played chain with no crossover filter: each role's level, the tweeter's delay and its polarity."""
    filters: dict[str, Any] = {}
    pipeline = []
    for index, role in enumerate(("woofer", "tweeter")):
        filters[driver_baseline_gain_name(role)] = {"type": "Gain", "parameters": {
            "gain": trims[index], "inverted": inverted and role == "tweeter"}}
        filters[driver_delay_name(role)] = {"type": "Delay", "parameters": {
            "delay": delay_us / 1000 if role == "tweeter" else 0.0, "unit": "ms"}}
        pipeline.append({"type": "Filter", "channels": [index], "names": [driver_delay_name(role), driver_baseline_gain_name(role)]})
    return {"filters": filters, "pipeline": pipeline}


@pytest.mark.parametrize("inverted", [False, True])
def test_the_error_is_the_model_against_the_sum_that_played(inverted):
    """The table's model through the chain a timing take played (no crossover here, so ``C_round`` divides out)
    rebuilds that take's measured sum: the error is near zero, and a wrong level is seen."""
    preset = _preset()
    measured = Corner(*next((r.fc_hz, r.order) for r in preset.crossover_regions))
    pair = _pair(measured)
    channels = preset.channel_map.primary_index_by_role
    assert channels == {"woofer": 0, "tweeter": 1}
    sign = -1 if inverted else 1
    # Three samples at 48 kHz: a Delay filter with no subsample plays whole samples.
    lag_s = ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"] + 62.5e-6
    summed = (_driver(GRID, "woofer") + sign * _driver(GRID, "tweeter") * 10 ** (-4 / 20)
              * np.exp(-2j * np.pi * GRID * lag_s))

    def error(trims: tuple[float, float]) -> float:
        played = played_reference(GRID, 20 * np.log10(np.abs(summed)), _played_graph(trims, 62.5, inverted=inverted),
                                  preset, (0.0, np.inf))
        assert played is not None
        return model_error_db(pair, measured, ANCHOR_US, played)

    assert error((0.0, -4.0)) < 0.05
    assert error((0.0, -10.0)) > 0.5


def _round_dir(tmp_path: Path) -> Path:
    return next(tmp_path.glob("campaigns/*"))


def _with_corner_evidence(tmp_path: Path, *, ungated: bool = True, gap: bool = True, timing_take: bool = True) -> None:
    """The first round's banked driver takes given ungated curves and an arrival gap, and a kept timing take whose
    banked sum played the base's chain, as MEASURE banks them."""
    artifacts = next(tmp_path.glob("campaigns/*/bundle/*/evidence/v1/artifacts/crossover_v2/*"))
    for path in artifacts.glob("positions/take-*.json"):
        record = json.loads(path.read_text())
        record["curves"] += list(_banked(MEASURED_FIXTURE).values()) if ungated else []
        record["analysis"]["anchor_delay_us"] = ANCHOR_US if gap else None
        path.write_text(json.dumps(record))
    if not timing_take:
        return
    # The played chain holds no crossover filter: the sum of both bare drivers at their own arrivals.
    played = _driver(GRID, "woofer") + _driver(GRID, "tweeter") * np.exp(
        -2j * np.pi * GRID * (ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"]))
    record = {"take_id": "timing-0", "graph_scope": "timing", "phase": "timing",
              "curves": [_curve("summed", played, (20.0, 20000.0))],
              "provenance": {"graph": {"config": _played_graph((0.0, 0.0), 0.0, inverted=False)}}}
    (artifacts / "positions" / "timing-0.json").write_text(json.dumps(record))
    manifest = json.loads((artifacts / "run_manifest.json").read_text())
    manifest["sets"].append({"set_id": "timing-set", "capture_basis": {"graph_scope": "timing", "role": "summed"},
                             "takes": [{"take_id": "timing-0", "record_id": "crossover_v2/capture-1/positions/timing-0.json",
                                        "selected": True}]})
    (artifacts / "run_manifest.json").write_text(json.dumps(manifest))


#: The walk rig's base corner, which its round composed into its curves.
MEASURED_FIXTURE = Corner(2500.0, 4)


@pytest.fixture
def first_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    return tmp_path


def _call(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = tune.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_the_table_walks_from_status_to_a_checked_document(first_round, capsys):
    _with_corner_evidence(first_round)
    assert _call(capsys, "status")[0] == 0
    round_id = _round_dir(first_round).name
    code, facts = _call(capsys, "facts", "--round", round_id)
    assert code == 0 and any(one["call"].split()[2:4] == ["fit", "topology"] for one in facts["next"])

    code, table = _call(capsys, "fit", "topology", "--round", round_id)

    assert code == 0, table
    assert table["needs"] == ["fc_hz"] and table["advisories"] == []
    assert table["base"] == MEASURED_FIXTURE._asdict() == table["measured_at"]
    assert table["error"]["sum_rms_db"] < 0.05
    columns, rows = table["table"]["columns"], table["table"]["rows"]
    assert columns == ["fc_hz", "order", "flatness_db", "reverse_null_db", "tweeter_travel_db"]
    assert [row[0] for row in rows] == sorted(row[0] for row in rows) and rows[0][0] == table["floor_hz"]
    assert all(value is not None for row in rows for value in row)
    document = first_round / "work" / "speaker.json"
    code, wrote = _call(capsys, "fit", "topology", "--round", round_id, "--brief", json.dumps({"fc_hz": rows[1][0]}),
                        "--out", str(document))
    assert code == 0, wrote
    assert json.loads(document.read_text())["sections"]["topology"] == {"fc_hz": rows[1][0], "order": 4}
    assert [one["call"].split()[2:4] for one in wrote["next"]] == [["fit", "driver"], ["check", str(document)]]
    code, driver = _call(capsys, *wrote["next"][0]["call"].split()[2:])
    assert code == 0, driver
    code, verdict = _call(capsys, *wrote["next"][1]["call"].split()[2:])
    assert code == 0, verdict


@pytest.mark.parametrize(("evidence", "outcome"), [
    ({"gap": False}, "corner_table_no_arrival_gap"),
    ({"timing_take": False}, "corner_table_no_measured_sum"),
    ({"ungated": False}, "fit_no_kept_driver_take"),
])
def test_a_table_says_what_it_lacks(first_round, capsys, evidence, outcome):
    _with_corner_evidence(first_round, **evidence)

    code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name)

    if outcome == "fit_no_kept_driver_take":
        assert (code, answer["code"]) == (1, outcome)
        return
    assert code == 0 and [one["code"] for one in answer["advisories"]] == [outcome]
    rows = answer["table"]["rows"]
    if outcome == "corner_table_no_arrival_gap":
        assert answer["error"]["sum_rms_db"] is None
        assert all(row[2] is None and row[3] is None and row[4] is not None for row in rows)
    else:
        assert answer["error"] == {"sum_rms_db": None}
        assert all(value is not None for row in rows for value in row)


def test_a_malformed_brief_names_the_valid_keys(first_round, capsys):
    _with_corner_evidence(first_round)

    code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name, "--brief", '{"fc":2000}')

    assert (code, answer["code"]) == (2, "fit_brief_malformed")
    assert answer["evidence"]["valid"] == ["fc_hz", "order", "corners_hz", "orders"]


def test_the_table_writes_what_check_judges_around_the_floor(first_round, capsys):
    """Twenty corners around the floor: ``fit --out`` and ``check`` of the same section agree on exit and code."""
    _with_corner_evidence(first_round)
    round_id = _round_dir(first_round).name
    floor = _call(capsys, "fit", "topology", "--round", round_id)[1]["floor_hz"]
    (first_round / "work").mkdir()
    for index, fc_hz in enumerate(np.round(np.geomspace(floor / 1.5, floor * 1.5, 20), 1)):
        document = first_round / "work" / f"door-{index}.json"
        fit_code, fit = _call(capsys, "fit", "topology", "--round", round_id, "--brief", json.dumps({"fc_hz": float(fc_hz)}),
                              "--out", str(document))
        if fit_code == 0:
            check_code, check = _call(capsys, "check", str(document), "--round", round_id)
            assert (check_code, check.get("code")) == (0, None), (fc_hz, check)
        else:
            document.write_text(json.dumps({"kind": DOCUMENT_KIND, "schema": 1,
                                            "rationale": "door", "sections": {"topology": {"fc_hz": float(fc_hz), "order": 4}}}))
            check_code, check = _call(capsys, "check", str(document), "--round", round_id)
            assert (check_code, check["code"]) == (fit_code, fit["code"]), (fc_hz, fit, check)
        assert (fit_code == 0) is bool(fc_hz >= floor)
