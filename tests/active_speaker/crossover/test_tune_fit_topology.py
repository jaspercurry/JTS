# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit topology``: the first speaker round prices each crossover corner (ADR-0469)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.active_speaker.graph.branch_chain import chain_response, crossover_response_complex
from jasper.active_speaker.graph.names import driver_baseline_gain_name, driver_delay_name
from jasper.active_speaker.tune.bank import publish_authored_candidate
from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.crossover.corner_rank import (
    BankedPair, corner_ladder, model_error_db, sum_flatness,
)
from jasper.active_speaker.takes.pose_curve import WINDOW_UNGATED, pose_curve_record
from jasper.active_speaker.takes.curves import parse_curve_complex
from jasper.active_speaker.rounds.prescription.judge import DOCUMENT_KIND
from jasper.active_speaker.crossover.summed_alignment import reference_from_graph
from jasper.active_speaker.crossover.analysis_priors import configured_crossover_transfers
from jasper.active_speaker.tune.candidate import MeasuredCrossoverAlignment
from jasper.audio_measurement.response.magnitude import crossover_null_depth_db, shoulder_span
from jasper.audio_measurement.response.comparison_bands import overlap_band_hz
from jasper.audio_measurement.response.evidence_grid import evidence_bins
from jasper.audio_measurement.stimulus.program import ExcitationProgram
from jasper.audio_measurement.program_analysis.model import DriverResponse
from jasper.cli import tune
from jasper.active_speaker.drivers.corner_evidence import round_preset
from jasper.cli.tune_document import _document_base
from tests.active_speaker_fixtures import mono_output_topology
from tests.measurement_session_fixtures import _preset, smooth_pose_curve
from tests.active_speaker.drivers.test_speaker_fit import composed_curves
from tests.cli.test_tune_walk import _first_speaker_round, _speaker

BANDS = {"woofer": (40.0, 6000.0), "tweeter": (900.0, 20000.0)}
#: Each driver's own arrival, s: the tweeter sits 0.3 ms nearer the microphone.
ARRIVAL_S = {"woofer": 2.9e-3, "tweeter": 2.6e-3}
ANCHOR_US = -(ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"]) * 1e6
NATIVE = np.fft.rfftfreq(65536, 1 / 48000)[1:]
GRID = NATIVE[evidence_bins(NATIVE)]
#: The walk rig's declared crossover.
BASE = (2500.0, 4)


def _driver(freqs: np.ndarray, role: str) -> np.ndarray:
    """A driver's own response M, no crossover: a second-order roll-off at each end of its band, and a bump so the
    two are not textbook."""
    lo, hi = BANDS[role]
    s = 1j * freqs
    f0 = 3000.0 if role == "woofer" else 2200.0
    bump = (1 + s / (5 * f0) * 2.0 + (s / f0) ** 2) / (1 + s / (5 * f0) * 0.7 + (s / f0) ** 2)
    return (s / lo) ** 2 / (1 + s / (0.7 * lo) + (s / lo) ** 2) / (1 + s / (0.7 * hi) + (s / hi) ** 2) * bump


def _lr(freqs: np.ndarray, fc_hz: float, order: int, highpass: bool) -> np.ndarray:
    return crossover_response_complex(freqs, (CrossoverSection(fc_hz, order, highpass),))


def _curve(role: str, tf: np.ndarray, band: tuple[float, float]) -> dict[str, Any]:
    """One ungated curve record through the record's one serializer."""
    return {**pose_curve_record(smooth_pose_curve(role, GRID, tf, band)), "window": WINDOW_UNGATED,
            "validity_floor_hz": None, "repeat_curves": []}


def _banked(fc_hz: float, order: int, tweeter_sign: int) -> dict[str, dict[str, Any]]:
    """Both drivers banked as MEASURE banks them, ``S = M·C_round/P``, no protection filter: the round tune's
    crossover and polarity composed in, each phase referenced to its own arrival."""
    return {"woofer": _curve("woofer", _driver(GRID, "woofer") * _lr(GRID, fc_hz, order, False), BANDS["woofer"]),
            "tweeter": _curve("tweeter", tweeter_sign * _driver(GRID, "tweeter") * _lr(GRID, fc_hz, order, True),
                              BANDS["tweeter"])}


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
    """The table's model through the chain a timing take played rebuilds that take's measured sum: the error is near
    zero with the played level, and a wrong level is seen."""
    preset = _preset()
    region, = preset.crossover_regions
    records = _banked(region.fc_hz, region.order, 1)
    (f, w, wb), (_, t, tb) = (parse_curve_complex(record) for record in records.values())
    pair = BankedPair(f, w, t, wb, tb)
    # Three samples at 48 kHz: a Delay filter with no subsample plays whole samples.
    lag_s = ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"] + 62.5e-6
    summed = (_driver(GRID, "woofer") + (-1 if inverted else 1) * _driver(GRID, "tweeter") * 10 ** (-4 / 20)
              * np.exp(-2j * np.pi * GRID * lag_s))
    configured, polarity = configured_crossover_transfers(preset)

    def error(trims: tuple[float, float]) -> float:
        played = reference_from_graph(GRID, 20 * np.log10(np.abs(summed)), _played_graph(trims, 62.5, inverted=inverted),
                                      output_channels=preset.channel_map.primary_index_by_role,
                                      configured_response_by_role=configured, configured_polarity_by_role=polarity,
                                      band_hz=(0.0, np.inf), played=True)
        assert played is not None
        return model_error_db(pair, region.fc_hz, ANCHOR_US, played)

    assert error((0.0, -4.0)) < 0.05
    assert error((0.0, -10.0)) > 0.5


def test_flatness_is_the_one_rule_of_rank_corners():
    """An asymmetric curve: ADR-0358's median level, not the mean, sets the flat line."""
    freqs = np.geomspace(1000, 4000, 41)
    curve = np.where(freqs > 2500, 6.0, 0.0)
    assert sum_flatness(freqs, curve, (1000.0, 4000.0))["rms_db"] == pytest.approx(
        float(np.sqrt(np.mean((curve - np.median(curve)) ** 2))), abs=1e-9)


@pytest.mark.parametrize(("floor", "ceiling", "base"), [(1000.0, 16000.0, 2500.0), (2500.0, 5000.0, 2500.0),
                                                        (2500.0, 5000.0, 2000.0)])
def test_the_ladder_keeps_its_floor_its_base_and_its_cap(floor, ceiling, base):
    ladder = corner_ladder(floor, ceiling, base)
    assert len(ladder) <= 9 and ladder[0] == min(floor, base) and floor in ladder and base in ladder
    assert ladder == sorted(set(ladder)) and max(ladder) <= max(ceiling, base)


def _round_dir(tmp_path: Path) -> Path:
    # A banked round holds bundle/; an authored base published beside it does not, and glob order is the filesystem's.
    return next(tmp_path.glob("campaigns/*/bundle")).parent


def _with_corner_evidence(tmp_path: Path, *, ungated: bool = True, gap: bool = True, timing_take: bool = True,
                          round_tune: tuple[float, int, bool] = (*BASE, False), floor_hz: float | None = None,
                          band_low_hz: float | None = None) -> None:
    """The first round banked as a real round banks it: its design draft with the crossover MEASURE compiled
    (here at ``round_tune``), each driver take's gated and ungated curves of the same drivers through it and its
    arrival gap, and a kept timing take whose banked sum played a chain with no crossover filter. ``floor_hz`` is the
    round's typed minimum crossover, ``band_low_hz`` its data-sheet band edge; the woofer's band is the span its takes
    swept."""
    fc_hz, order, inverted = round_tune
    banked = _round_dir(tmp_path) / "design-draft.json"
    draft = {**json.loads(banked.read_text()),
             "driver_research": json.loads((tmp_path / "draft.json").read_text())["driver_research"]}
    candidate, = draft["driver_research"]["crossover_candidates"]
    candidate.update(frequency_hz=fc_hz, slope_db_per_octave=6.0 * order,
                     upper_polarity="inverted" if inverted else "non-inverted")
    for driver in draft["manual_settings"]["drivers"]:
        if driver["role"] == "tweeter" and floor_hz:
            driver.update(recommended_highpass_hz=floor_hz, required_protection_filters=[
                {"kind": "highpass", "cutoff_hz": floor_hz, "minimum_slope_db_per_octave": 24.0}])
        if driver["role"] == "tweeter" and band_low_hz:
            driver["measurement_band_hz"] = [band_low_hz, 20000.0]
        if driver["role"] == "woofer":
            driver["measurement_band_hz"] = [40.0, 4000.0]
    banked.write_text(json.dumps(draft))
    preset, _ = round_preset(draft)
    raw = [DriverResponse(role=role, freqs_hz=GRID, magnitude_db=20 * np.log10(np.abs(tf)), complex_tf=tf,
                          gating={"window_ms": 50.0}, snr=None, validity_floor_hz=180)
           for role in BANDS for tf in (_driver(GRID, role),)]
    artifacts = next(tmp_path.glob("campaigns/*/bundle/*/evidence/v1/artifacts/crossover_v2/*"))
    for path in artifacts.glob("positions/take-*.json"):
        record = json.loads(path.read_text())
        program = ExcitationProgram.from_dict(record["program"])
        record["curves"] = [*composed_curves([replace(one, repeat_responses=(one, one)) for one in raw], preset, program),
                            *(_banked(fc_hz, order, -1 if inverted else 1).values() if ungated else ())]
        record["analysis"]["anchor_delay_us"] = ANCHOR_US if gap else None
        path.write_text(json.dumps(record))
    if not timing_take:
        return
    # The take played an inverted tweeter three samples late.
    played = _driver(GRID, "woofer") - _driver(GRID, "tweeter") * np.exp(
        -2j * np.pi * GRID * (ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"] + 62.5e-6))
    record = {"take_id": "timing-0", "graph_scope": "timing", "phase": "timing",
              "curves": [_curve("summed", played, (20.0, 20000.0))],
              "provenance": {"graph": {"config": _played_graph((0.0, 0.0), 62.5, inverted=True)}}}
    (artifacts / "positions" / "timing-0.json").write_text(json.dumps(record))
    manifest = json.loads((artifacts / "run_manifest.json").read_text())
    manifest["sets"].append({"set_id": "timing-set", "capture_basis": {"graph_scope": "timing", "role": "summed"},
                             "takes": [{"take_id": "timing-0", "record_id": "crossover_v2/capture-1/positions/timing-0.json",
                                        "selected": True}]})
    (artifacts / "run_manifest.json").write_text(json.dumps(manifest))


@pytest.fixture
def first_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _speaker(tmp_path, monkeypatch, mono_output_topology())
    _first_speaker_round(tmp_path)
    return tmp_path


def _call(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    code = tune.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


#: A base unlike the round: other trims, a delay that is no whole number of samples, and its own polarity.
TRIMS = (-1.0, -4.0)
DELAY_US = 37.3


def _base(tmp_path: Path, trims: tuple[float, float], inverted: bool = False, alignment: str = "keep") -> str:
    """A base unlike the round, published beside it: ``trims``, a delay, a polarity; its fingerprint."""
    declared = _document_base({}, None)[0].candidate
    region, = declared.source_preset.crossover_regions
    preset = replace(declared.source_preset, crossover_regions=(
        replace(region, upper_polarity="inverted" if inverted else "non-inverted"),))
    return publish_authored_candidate(replace(
        declared, source_preset=preset, role_attenuations_db={"woofer": trims[0], "tweeter": trims[1]},
        alignment=MeasuredCrossoverAlignment(DELAY_US, "tweeter", alignment),
        analysis={"measurement_status": "unmeasured"}), root=tmp_path / "bank").fingerprint


@pytest.mark.parametrize(("round_inverted", "base_inverted", "alignment"), [
    (False, True, "keep"), (True, False, "invert")])
def test_each_row_is_the_tune_the_driver_fit_makes_at_that_corner(first_round, capsys, round_inverted, base_inverted,
                                                                   alignment):
    """ADR-0475, direct simulation: a round run with one tune (its own corner, order and polarity) and a base with
    another (trims, a delay, a polarity). Each row's metrics are those of the sum of the tune ``fit driver`` writes at
    that corner (its filters, its solved trims) with the base's timing, the delay in whole samples, within 0.05 dB."""
    _with_corner_evidence(first_round, round_tune=(2000.0, 8, round_inverted))
    on = ("--round", _round_dir(first_round).name, "--root", str(first_round / "bank"),
          "--base", _base(first_round, TRIMS, base_inverted, alignment))

    code, table = _call(capsys, "fit", "topology", *on)

    assert code == 0, table
    assert table["measured_at"] == {"fc_hz": 2000.0, "order": 8} and table["base"] == {"fc_hz": BASE[0], "order": BASE[1]}
    sign = (-1 if base_inverted else 1) * (-1 if alignment == "invert" else 1)
    lag_s = ARRIVAL_S["tweeter"] - ARRIVAL_S["woofer"] + round(DELAY_US * 48e-3) / 48000
    for fc_hz, order, flatness, null, _ in table["table"]["rows"]:
        document = first_round / "work" / f"{fc_hz:g}.json"
        assert _call(capsys, "fit", "topology", *on, "--brief", json.dumps({"fc_hz": fc_hz}), "--out", str(document))[0] == 0
        tune = _call(capsys, "fit", "driver", *on, "--out", str(document))[1]
        woofer, tweeter = (_driver(GRID, role) * _lr(GRID, fc_hz, order, role == "tweeter")
                           * 10 ** (tune["roles"][role]["trim"]["solved_db"] / 20)
                           * chain_response([one for one in tune["driver"]["filters"] if one["role"] == role], GRID)
                           for role in ("woofer", "tweeter"))
        tweeter = tweeter * np.exp(-2j * np.pi * GRID * lag_s)
        band = overlap_band_hz(fc_hz, tweeter_sweep_lo_hz=BANDS["tweeter"][0], woofer_sweep_hi_hz=BANDS["woofer"][1])
        truth = sum_flatness(GRID, 20 * np.log10(np.abs(woofer + sign * tweeter)), band)["rms_db"]
        shoulders = shoulder_span(GRID, crossover_fc_hz=fc_hz, overlap_hz=band).used_hz
        null_truth = crossover_null_depth_db(GRID, 20 * np.log10(np.abs(woofer - sign * tweeter)), fc_hz, shoulders_hz=shoulders)
        assert (flatness, null) == (pytest.approx(truth, abs=0.05), pytest.approx(null_truth, abs=0.05)), fc_hz


def test_the_rows_hold_no_base_trim_and_the_error_holds_the_played_one(first_round, capsys):
    """ADR-0475: a base whose tweeter trim is 10 dB lower prices the same rows; the error is the played chain's."""
    _with_corner_evidence(first_round)
    tables = [_call(capsys, "fit", "topology", "--round", _round_dir(first_round).name, "--root", str(first_round / "bank"),
                    "--base", _base(first_round, trims))[1] for trims in (TRIMS, (TRIMS[0], TRIMS[1] - 10.0))]

    assert tables[0]["table"]["rows"] == tables[1]["table"]["rows"]
    assert tables[0]["error"] == tables[1]["error"] and tables[0]["error"]["sum_rms_db"] < 0.05


def test_a_row_the_solver_cannot_solve_has_no_sum_and_says_why(first_round, capsys):
    """ADR-0475: the woofer's takes do not reach a 5000 Hz corner: no trim, no sum, never the base's trims."""
    _with_corner_evidence(first_round)

    code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name,
                         "--brief", '{"corners_hz":[5000]}')

    rows = {row[0]: row for row in answer["table"]["rows"]}
    assert code == 0 and rows[5000.0][2:4] == [None, None] and None not in rows[BASE[0]]
    assert [(one["code"], one["at"]) for one in answer["advisories"] if one["unit"] == "trims"] == [
        ("handover_band_unmeasured", {"fc_hz": 5000.0, "order": BASE[1]})]


def test_the_default_table_prices_each_corner_from_the_floor(first_round, capsys):
    """The walk from ``status`` through the table to a checked document: ``tests/cli/test_tune_walk.py``."""
    _with_corner_evidence(first_round)

    code, table = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name)

    assert code == 0, table
    assert table["needs"] == ["fc_hz"] and table["advisories"] == [] and "tweeter_band_low_hz" not in table
    assert table["base"] == {"fc_hz": BASE[0], "order": BASE[1]} == table["measured_at"]
    assert table["error"]["sum_rms_db"] < 0.05
    columns, rows = table["table"]["columns"], table["table"]["rows"]
    assert columns == ["fc_hz", "order", "flatness_db", "reverse_null_db", "tweeter_travel_db"]
    assert [row[0] for row in rows] == sorted(row[0] for row in rows) and rows[0][0] == table["floor_hz"]
    assert all(value is not None for row in rows for value in row)
    # The peak of |LR4 high-pass| / f² is at the corner and goes as 1 / fc²: 12 dB for each octave.
    travel_db = [40 * np.log10(BASE[0] / row[0]) for row in rows]
    assert [row[4] for row in rows] == pytest.approx(travel_db, abs=0.05)


@pytest.mark.parametrize(("evidence", "outcome"), [
    ({"gap": False}, "corner_table_no_arrival_gap"),
    ({"timing_take": False}, "corner_table_no_measured_sum"),
    ({"ungated": False}, "fit_no_kept_driver_take"),
])
def test_a_table_says_what_it_lacks(first_round, capsys, evidence, outcome):
    _with_corner_evidence(first_round, **evidence)

    code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name)

    if outcome == "fit_no_kept_driver_take":
        assert (code, answer["code"], answer["evidence"]) == (1, outcome, {"kept": 2, "with_ungated_curves": 0})
        return
    assert code == 0 and [one["code"] for one in answer["advisories"]] == [outcome]
    rows = answer["table"]["rows"]
    if outcome == "corner_table_no_arrival_gap":
        assert answer["error"]["sum_rms_db"] is None
        assert all(row[2] is None and row[3] is None and row[4] is not None for row in rows)
    else:
        assert answer["error"] == {"sum_rms_db": None}
        assert all(value is not None for row in rows for value in row)


def _no_round_tune(tmp_path: Path) -> None:
    """The round's banked draft, with no crossover to compile."""
    banked = _round_dir(tmp_path) / "design-draft.json"
    banked.write_text(json.dumps({key: value for key, value in json.loads(banked.read_text()).items()
                                  if key != "driver_research"}))


def test_a_round_whose_tune_record_is_unreadable_refuses(first_round, capsys):
    _with_corner_evidence(first_round)
    _no_round_tune(first_round)

    code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name)

    assert (code, answer["code"]) == (1, "evidence_unreadable")


@pytest.mark.parametrize(("brief", "code", "valid"), [
    ('{"fc":2000}', "fit_brief_malformed", ["fc_hz", "order", "corners_hz", "orders"]),
    ('{"fc_hz":3000,"order":3}', "topology_order_unsupported", [2, 4, 8]),
])
def test_a_brief_is_judged_by_its_own_owner(first_round, capsys, brief, code, valid):
    _with_corner_evidence(first_round)

    exit_code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name, "--brief", brief)

    assert answer["code"] == code and exit_code in (1, 2)
    if valid:
        assert answer["evidence"]["valid"] == valid


def test_a_corner_with_no_measured_data_under_it_has_no_sum_metric(first_round, capsys):
    _with_corner_evidence(first_round)

    code, answer = _call(capsys, "fit", "topology", "--round", _round_dir(first_round).name,
                         "--brief", '{"corners_hz":[12000]}')

    row = next(row for row in answer["table"]["rows"] if row[0] == 12000.0)
    assert code == 0 and row[2] is None and row[3] is None


def test_the_base_row_is_a_reference_below_the_floor(first_round, capsys):
    """A floor declared above the base corner: the base stays a row and is never judged; a brief that asks for it
    is, and its refusal leads to the bare table."""
    _with_corner_evidence(first_round, floor_hz=3000.0)
    on = ("--round", _round_dir(first_round).name)

    code, table = _call(capsys, "fit", "topology", *on)
    assert code == 0, table
    rows = [row[0] for row in table["table"]["rows"]]
    assert rows[0] == BASE[0] < table["floor_hz"] == rows[1]

    code, refused = _call(capsys, "fit", "topology", *on, "--brief", json.dumps({"fc_hz": BASE[0]}))
    assert (code, refused["code"]) == (1, "below_declared_floor")
    assert "--brief" not in refused["next"][0]["call"]


def test_a_band_edge_above_the_typed_minimum_is_priced_shown_once_and_advised_where_written(first_round, capsys):
    """ADR-0471: band edge 3000 Hz above the typed minimum 2500 Hz. The ladder prices corners from the minimum, the
    answer shows the edge once, and a corner written between the two carries the door's advisory into ``check``."""
    _with_corner_evidence(first_round, band_low_hz=3000.0)
    on = ("--round", _round_dir(first_round).name)

    code, table = _call(capsys, "fit", "topology", *on)
    assert code == 0, table
    rows = [row[0] for row in table["table"]["rows"]]
    assert (table["floor_hz"], table["tweeter_band_low_hz"], table["advisories"]) == (BASE[0], 3000.0, [])
    between = next(hz for hz in rows if BASE[0] < hz < 3000.0)

    document = first_round / "work" / "between.json"
    code, wrote = _call(capsys, "fit", "topology", *on, "--brief", json.dumps({"fc_hz": between}), "--out", str(document))
    advisory = {"code": "below_upper_driver_band", "section": "topology", "at": {"fc_hz": between},
                "value": between, "limit": 3000.0, "unit": "Hz"}
    assert (code, wrote["advisories"]) == (0, [advisory]), wrote
    code, verdict = _call(capsys, "check", str(document), *on)
    assert (code, verdict["sections"]["topology"]["advisories"]) == (0, [advisory]), verdict

    code, refused = _call(capsys, "fit", "topology", *on, "--brief", json.dumps({"fc_hz": BASE[0] - 1.0}))
    assert (code, refused["code"]) == (1, "below_declared_floor")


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
            document.write_text(json.dumps({"kind": DOCUMENT_KIND, "schema": 1, "rationale": "door",
                                            "sections": {"topology": {"fc_hz": float(fc_hz), "order": 4}}}))
            check_code, check = _call(capsys, "check", str(document), "--round", round_id)
            assert (check_code, check["code"]) == (fit_code, fit["code"]), (fc_hz, fit, check)
        assert (fit_code == 0) is bool(fc_hz >= floor)


def _unkept(tmp_path: Path) -> None:
    """The round's driver takes, each not kept."""
    path = next(tmp_path.glob("campaigns/*/bundle/*/evidence/v1/artifacts/crossover_v2/*/run_manifest.json"))
    manifest = json.loads(path.read_text())
    for group in manifest["sets"]:
        if group["capture_basis"].get("graph_scope") != "timing":
            for take in group["takes"]:
                take["selected"] = False
    path.write_text(json.dumps(manifest))


@pytest.mark.parametrize(("evidence", "then"), [
    ({}, None), ({"gap": False}, None), ({"timing_take": False}, None), ({"ungated": False}, None),
    ({}, _unkept), ({}, _no_round_tune)])
def test_facts_offers_the_table_exactly_when_the_table_answers(first_round, capsys, evidence, then):
    _with_corner_evidence(first_round, **evidence)
    if then:
        then(first_round)
    round_id = _round_dir(first_round).name

    calls = [one["call"].split()[2:4] for one in _call(capsys, "facts", "--round", round_id)[1]["next"]]
    code, _ = _call(capsys, "fit", "topology", "--round", round_id)

    assert (["fit", "topology"] in calls) is (code == 0)
    assert (["schema", "topology"] in calls) is (code != 0)


@pytest.mark.parametrize(("then", "evidence"), [
    (_unkept, {"kept": 0, "takes": 2}), (lambda _: None, {"kept": 2, "with_ungated_curves": 0})])
def test_a_round_with_no_corner_take_is_refused_by_its_true_cause(first_round, capsys, then, evidence):
    _with_corner_evidence(first_round, ungated=False)
    then(first_round)
    round_id = _round_dir(first_round).name

    code, answer = _call(capsys, "fit", "topology", "--round", round_id)

    assert (code, answer["code"], answer["evidence"]) == (1, "fit_no_kept_driver_take", evidence)
    if not evidence["kept"]:
        assert _call(capsys, "fit", "driver", "--round", round_id)[1]["evidence"] == evidence


@pytest.mark.parametrize(("ungated", "readable"), [(True, True), (False, True), (True, False)])
def test_facts_names_the_crossover_the_round_was_measured_with(first_round, capsys, ungated, readable):
    _with_corner_evidence(first_round, ungated=ungated, round_tune=(2000.0, 8, False))
    if not readable:
        _no_round_tune(first_round)
    round_id = _round_dir(first_round).name

    facts = _call(capsys, "facts", "--round", round_id)[1]

    if not readable:
        assert "measured_at" not in facts
        return
    assert facts["measured_at"] == {"fc_hz": 2000.0, "order": 8}
    if ungated:
        assert facts["measured_at"] == _call(capsys, "fit", "topology", "--round", round_id)[1]["measured_at"]


def test_a_brief_at_the_base_corner_under_the_band_edge_carries_checks_advisories(first_round, capsys):
    """ADR-0469 keeps the base row unjudged in the table; a brief that writes the base corner is judged as written."""
    _with_corner_evidence(first_round, band_low_hz=3000.0)
    on = ("--round", _round_dir(first_round).name)
    document = first_round / "work" / "base.json"

    code, wrote = _call(capsys, "fit", "topology", *on, "--brief", json.dumps({"fc_hz": BASE[0]}), "--out", str(document))
    check_code, verdict = _call(capsys, "check", str(document), *on)

    assert (code, check_code) == (0, 0), (wrote, verdict)
    assert [one["code"] for one in wrote["advisories"]] == ["below_upper_driver_band"]
    assert wrote["advisories"] == verdict["sections"]["topology"]["advisories"]


@pytest.mark.parametrize("fc_hz", [3150.0, BASE[0]])
def test_the_driver_fit_fits_at_the_documents_corner(first_round, capsys, fc_hz):
    """ADR-0474: a document's corner above the measured one widens the woofer's band and is named; at the measured
    corner nothing is named. With no document the fit is at the round candidate's corner (2400 Hz here), named."""
    _with_corner_evidence(first_round)
    on = ("--round", _round_dir(first_round).name)
    document = first_round / "work" / "tune.json"
    assert _call(capsys, "fit", "topology", *on, "--brief", json.dumps({"fc_hz": fc_hz}), "--out", str(document))[0] == 0

    plain = _call(capsys, "fit", "driver", *on)[1]
    code, fitted = _call(capsys, "fit", "driver", *on, "--out", str(document))

    assert code == 0, fitted
    assert plain["fitted_at"] == {"fc_hz": 2400.0, "order": BASE[1]}
    if fc_hz == BASE[0]:
        assert "fitted_at" not in fitted
        return
    assert fitted["fitted_at"] == {"fc_hz": fc_hz, "order": BASE[1]}
    assert fitted["roles"]["woofer"]["fit_band_hz"][1] > plain["roles"]["woofer"]["fit_band_hz"][1]


def test_a_corner_moved_down_fits_no_tweeter_boost_below_its_floor(first_round, capsys):
    """ADR-0474: the tweeter's protective high-pass at 1600 Hz, the corner moved from 2500 to 2000 Hz: its fit band
    stays above the floor, no boost is centred below it, and check accepts the document."""
    draft = json.loads((first_round / "draft.json").read_text())
    tweeter, = (one for one in draft["driver_research"]["drivers"] if one["role"] == "tweeter")
    tweeter["recommended_highpass_hz"] = 1600.0
    (first_round / "draft.json").write_text(json.dumps(draft))
    _with_corner_evidence(first_round, floor_hz=1600.0)
    on = ("--round", _round_dir(first_round).name)
    document = first_round / "work" / "tune.json"
    assert _call(capsys, "fit", "topology", *on, "--brief", '{"fc_hz":2000}', "--out", str(document))[0] == 0

    code, fitted = _call(capsys, "fit", "driver", *on, "--brief", '{"boost":"any"}', "--out", str(document))

    assert code == 0 and fitted["fitted_at"] == {"fc_hz": 2000.0, "order": BASE[1]}, fitted
    assert fitted["roles"]["tweeter"]["fit_band_hz"][0] > 1600.0
    assert all(one["freq"] >= 1600.0 for one in fitted["driver"]["filters"] if one["gain"] > 0)
    assert _call(capsys, "check", str(document), *on)[0] == 0
