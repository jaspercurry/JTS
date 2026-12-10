# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Room prescriptions are bounded by their measured spatial median."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.active_speaker.bundles import mark_state
from jasper.active_speaker.candidate_bank import banked_candidates, find_banked_candidate, publish_authored_candidate
from jasper.active_speaker.branch_chain import chain_response
from jasper.active_speaker.measured_crossover_candidate import (
    candidate_room_peqs,
)
from jasper.audio_measurement.evidence_reasons import REASON_TOO_FEW_POSITIONS, ROOM_NOT_BANKED, SET_REQUIRED
from jasper.audio_measurement.room_boundary import ROOM_FLOOR_HZ
from jasper.audio_measurement.seat_figures import spread_rms_db
from jasper.audio_measurement.room_limits import (
    ROOM_BOOST_MAX_DIP_DB, ROOM_BOOST_PRESENCE_MIN_FRACTION, ROOM_MAX_FILTER_BOOST_DB, ROOM_MAX_FILTERS_PER_SIDE,
    ROOM_MAX_TOTAL_BOOST_DB, ROOM_PEQ_Q_MAX, ROOM_PEQ_Q_MIN, boost_cap_db, spatial_support,
)
from jasper.active_speaker.crossover_v2.room_selection import select_seat_takes
from jasper.active_speaker.crossover_v2.room_views import (
    room_ceiling,
    room_median,
    room_median_sha256,
)
from jasper.active_speaker.crossover_v2.record_index import measurement_documents
from jasper.active_speaker.crossover_v2.round_inputs import ROUND_PACKET_SCHEMA, resolve_set, round_inputs, set_view_out
from jasper.active_speaker.crossover_v2.room_analysis import composed_grid
from jasper.active_speaker.crossover_v2.room_prescription import (
    BOOST_NOT_ADMITTED,
    COMPOSED_BOOST_EXCEEDED,
    FILTER_BOOST_TOO_HIGH,
    FILTER_COUNT_EXCEEDED,
    FILTER_OUTSIDE_REGION,
    FILTER_Q_OUT_OF_RANGE,
    ROOM_MEDIAN_UNAVAILABLE,
    ROOM_COMPOSED_TOLERANCE_DB,
    ROOM_PRESCRIPTION_KIND,
    FILTER_MALFORMED,
    SIDE_MALFORMED,
    TAPER_VIOLATED,
    RoomPrescriptionRefused,
    preview_room_prescription,
    read_room_median,
    read_room_prescription,
    room_prescription_to_candidate_fields,
)
from jasper.active_speaker.round_bank import bank_round
from jasper.active_speaker.round_bookkeeping import run_bookkeeping
from jasper.platform.biquad import PeqFilter
from jasper.active_speaker.tuning_calls import program_call, tune_call
from jasper.active_speaker.crossover_v2.refusal_copy import NEXT_CALLS
from jasper.cli import tune
from jasper.platform.id_prefix import ID_AMBIGUOUS

from tests.crossover_v2_banked_round import SEAT_GRID_HZ, bank_seat_round
from tests.active_speaker_fixtures import base_is
from tests.run_manifest_fixture import IN_ROOM_CLEARED, manifest_set, write_manifest
from tests.room_median_fixture import analyzed_room_documents as analyzed_room_documents
from tests.test_active_speaker_measured_crossover_candidate import _candidate
from tests.test_bass_extension_dynamic import _descriptor as _bass_descriptor

#: The digest the fixture document echoes when the test does not care which.
MEDIAN_SHA256 = "a" * 64

#: The fixture room's own three features, Hz: a mode, a dip the seats agree on,
#: and an interference null. Named so a refusal reads as the shape it is.
MODE_HZ = 33.0
DIP_HZ = 45.0
NULL_HZ = 90.0
#: Where the seats disagree most (sigma 9 dB), so the floor a cut there is
#: disclosed against sits well above the strategy's own.
WIDE_SPREAD_HZ = 200.0
CEILING_HZ = 350.0
#: Seats in the fixture cloud. Five of them see the dip, which clears the 70%
#: presence bar by one seat.
SEATS = 7
#: The sides the fixture speaker declares -- a mono cabinet declares one.
SIDES = ("mono",)


def _bell(freq_hz: float, center_hz: float, depth_db: float, sigma: float) -> float:
    """One log-symmetric feature, ``sigma`` in octaves."""
    return depth_db * math.exp(-((math.log2(freq_hz / center_hz)) / sigma) ** 2)


def _room_median(*, present: int = 5, window: str = "ungated", dip_hz: float = DIP_HZ) -> dict[str, Any]:
    """One round's median document: 1/12-octave, 20 Hz to just under 400."""
    freqs = [
        freq for freq in (20.0 * 2.0 ** (step / 12.0) for step in range(52))
        if freq <= CEILING_HZ
    ]
    return {
        "freqs_hz": freqs,
        "median_db": [
            _bell(freq, MODE_HZ, 6.0, 0.15)
            + _bell(freq, dip_hz, -8.0, 0.22)
            + _bell(freq, NULL_HZ, -14.0, 0.04)
            for freq in freqs
        ],
        "spread_db": [
            9.0 if abs(math.log2(freq / WIDE_SPREAD_HZ)) <= 0.25 else 2.0
            for freq in freqs
        ],
        "n_positions": SEATS,
        "positions": [
            {
                "id": f"seat-{index}",
                "deviation_db": [
                    6.0
                    if index >= present and abs(math.log2(freq / dip_hz)) <= 0.2
                    else 0.0
                    for freq in freqs
                ],
            }
            for index in range(SEATS)
        ],
        "ceiling_hz": CEILING_HZ,
        "ceiling_source": "applied_candidate",
        "window": window,
    }


#: The correction the fixture room asks for: the mode cut, the agreed dip
#: filled to half its depth, and a modest cut where the seats disagree.
ACCEPTED_FILTERS = [
    {"freq": MODE_HZ, "q": 3.0, "gain": -5.0},
    {"freq": DIP_HZ, "q": 3.0, "gain": 4.0},
    {"freq": WIDE_SPREAD_HZ, "q": 4.0, "gain": -4.0},
]


def _document(
    *,
    filters: list[dict[str, Any]] | None = None,
    sha256: str = MEDIAN_SHA256,
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "artifact_schema_version": 1,
        "kind": ROOM_PRESCRIPTION_KIND,
        "room_median_sha256": sha256,
        "prescriber": {"model": "a model", "operator": "an operator"},
        "sides": {"mono": ACCEPTED_FILTERS if filters is None else filters},
        **overrides,
    }


def _read(document: dict[str, Any], median: dict[str, Any] | None = None):
    return read_room_prescription(
        document,
        room_median=read_room_median(median or _room_median()),
        room_median_sha256=MEDIAN_SHA256,
        round_id="round-7",
        sides=SIDES,
    )


def test_no_document_is_the_deterministic_path():
    assert read_room_prescription(
        None,
        room_median=read_room_median(_room_median()),
        room_median_sha256=MEDIAN_SHA256,
        round_id="round-7",
        sides=SIDES,
    ) is None


@pytest.mark.parametrize("break_document", [
    lambda raw: raw["positions"][0].update(deviation_db=[0.0, 0.0]),
    lambda raw: raw.pop("spread_db"),
], ids=["row_length", "missing_spread"])
def test_an_unreadable_median_is_not_evidence(break_document):
    broken = _room_median()
    break_document(broken)
    with pytest.raises(RoomPrescriptionRefused) as excinfo:
        read_room_median(broken)
    assert excinfo.value.reason == ROOM_MEDIAN_UNAVAILABLE


@pytest.mark.parametrize(
    "reason,document,median_knobs",
    [
        *(pytest.param(
            FILTER_MALFORMED, {"filters": [{"freq": DIP_HZ, "q": q, "gain": -3.0}]}, {},
            id=f"q_the_dsp_cannot_realise_{q}",
        ) for q in (-1.0, 0.0)),
        pytest.param(
            FILTER_MALFORMED, {"filters": [{"freq": 24_000.0, "q": 3.0, "gain": -3.0}]}, {},
            id="freq_at_nyquist",
        ),
        pytest.param(
            FILTER_MALFORMED, {"filters": [{"freq": DIP_HZ, "q": 3.0, "gain": 20000.0}]}, {},
            id="gain_the_arithmetic_cannot_evaluate",
        ),
        pytest.param(
            SIDE_MALFORMED, {"sides": {"left": ACCEPTED_FILTERS}}, {},
            id="a_side_this_speaker_does_not_declare",
        ),
        pytest.param(
            SIDE_MALFORMED,
            {"sides": {"mono": ACCEPTED_FILTERS, " mono ": ACCEPTED_FILTERS}},
            {},
            id="one_side_named_twice_around_whitespace",
        ),
        pytest.param(
            ROOM_MEDIAN_UNAVAILABLE, {}, {"window": "gated"},
            id="a_median_the_gate_measured_instead_of_the_room",
        ),
    ],
)
def test_the_room_door_refuses_shape_and_integrity_by_slug(reason, document, median_knobs):
    with pytest.raises(RoomPrescriptionRefused) as excinfo:
        _read(_document(**document), _room_median(**median_knobs))
    assert excinfo.value.reason == reason


#: An admitted boost below the knee whose skirt stays open at the ceiling.
_TAPER = [{"freq": 250.0, "q": 1.0, "gain": 4.0}, {"freq": 282.0, "q": 8.0, "gain": -2.0}]


@pytest.mark.parametrize("filters,median_knobs,code,at,limit,unit,value", [
    pytest.param([{"freq": 380.0, "q": 3.0, "gain": -3.0}], {}, FILTER_OUTSIDE_REGION,
                 {"side": "mono", "filter": 0}, CEILING_HZ, "Hz", 380.0, id="above_the_ceiling"),
    pytest.param([{"freq": 10.0, "q": 3.0, "gain": -3.0}], {}, FILTER_OUTSIDE_REGION,
                 {"freq_hz": 10.0}, ROOM_FLOOR_HZ, "Hz", 10.0, id="below_the_floor"),
    pytest.param([{"freq": DIP_HZ, "q": 0.5, "gain": -3.0}], {}, FILTER_Q_OUT_OF_RANGE,
                 {"filter": 0}, ROOM_PEQ_Q_MIN, "Q", 0.5, id="q_below_the_range"),
    pytest.param([{"freq": DIP_HZ, "q": 9.0, "gain": -3.0}], {}, FILTER_Q_OUT_OF_RANGE,
                 {"filter": 0}, ROOM_PEQ_Q_MAX, "Q", 9.0, id="q_above_the_range"),
    pytest.param([{"freq": DIP_HZ, "q": 3.0, "gain": 7.0}], {}, FILTER_BOOST_TOO_HIGH,
                 {"filter": 0}, ROOM_MAX_FILTER_BOOST_DB, "dB", 7.0, id="boost_past_the_filter_cap"),
    pytest.param([{"freq": DIP_HZ, "q": 3.0, "gain": 5.0}, {"freq": DIP_HZ + 0.5, "q": 3.0, "gain": 5.0}], {},
                 COMPOSED_BOOST_EXCEEDED, {"side": "mono"}, ROOM_MAX_TOTAL_BOOST_DB, "dB", 10.0,
                 id="side_total_boost_past_the_cap"),
    pytest.param([{"freq": 30.0 + index, "q": 3.0, "gain": -1.0} for index in range(9)], {},
                 FILTER_COUNT_EXCEEDED, {"side": "mono"}, ROOM_MAX_FILTERS_PER_SIDE, "filters", 9,
                 id="more_filters_than_the_threshold"),
    pytest.param(ACCEPTED_FILTERS, {"present": 4}, BOOST_NOT_ADMITTED,
                 {"filter": 1, "reason": "insufficient_presence"}, ROOM_BOOST_PRESENCE_MIN_FRACTION, "fraction",
                 4 / SEATS, id="boost_the_seats_do_not_agree_on"),
    pytest.param([{"freq": NULL_HZ, "q": 4.0, "gain": 3.0}], {}, BOOST_NOT_ADMITTED,
                 {"filter": 0, "reason": "dip_too_deep"}, -ROOM_BOOST_MAX_DIP_DB, "dB", None,
                 id="boost_into_an_interference_null"),
    pytest.param([{"freq": 80.0, "q": 4.0, "gain": 3.0}], {"dip_hz": 80.0}, BOOST_NOT_ADMITTED,
                 {"filter": 0, "reason": "dip_too_deep", "evaluated_at_hz": 89.8}, -ROOM_BOOST_MAX_DIP_DB, "dB", None,
                 id="boost_on_a_dip_joined_to_a_null"),
])
def test_a_taste_rule_is_accepted_with_an_advisory_carrying_its_number(
        filters, median_knobs, code, at, limit, unit, value):
    """ADR-0461: the choice stands, the receipt shows the number, and the candidate takes it."""
    prescription = _read(_document(filters=filters), _room_median(**median_knobs))
    receipt = prescription.to_dict()
    advisory, = [entry for entry in receipt["advisories"] if entry["code"] == code]
    assert (advisory["section"], advisory["unit"]) == ("room", unit)
    assert at.items() <= advisory["at"].items()
    assert ("evaluated_at_hz" in at) == ("evaluated_at_hz" in advisory["at"])
    if limit is not None:
        assert advisory["limit"] == pytest.approx(limit)
    if value is not None:
        assert advisory["value"] == pytest.approx(value)
    else:
        assert advisory["limit"] - advisory["value"] > ROOM_COMPOSED_TOLERANCE_DB
    assert list(prescription.sides["mono"]) == filters
    fields = room_prescription_to_candidate_fields(prescription)["room_correction"]
    assert candidate_room_peqs(_candidate(room_correction=fields)) == tuple(PeqFilter(**entry) for entry in filters)
    boosts = [entry["freq"] for entry in filters if entry["gain"] > 0.0]
    assert [finding["freq_hz"] for finding in receipt["admissions"]] == boosts
    assert fields["basis"]["admitted_boosts_hz"] == [
        finding["freq_hz"] for finding in receipt["admissions"] if finding["admitted"]]
    if code == BOOST_NOT_ADMITTED:
        assert advisory["at"]["freq_hz"] not in fields["basis"]["admitted_boosts_hz"]


@pytest.mark.parametrize("echo,author", [(None, None), ("b" * 64, {}), ("", {"model": "m"})])
def test_optional_median_echo_and_author_are_disclosed(echo, author):
    raw = _document()
    raw.pop("room_median_sha256")
    raw.pop("prescriber")
    if echo is not None:
        raw.update(room_median_sha256=echo, prescriber=author)
    receipt = _read(raw).to_dict()
    assert receipt["room_median_sha256"] == MEDIAN_SHA256
    assert receipt["round_id"] == "round-7"
    assert receipt["answers_median"] is (None if echo is None else False)
    assert receipt["prescriber"] == {"model": "m" if author else "", "operator": ""}
    preview = preview_room_prescription(raw, room_median=read_room_median(_room_median()),
                                       room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=SIDES)
    assert {key: preview[key] for key in ("room_median_sha256", "round_id", "answers_median")} == {
        key: receipt[key] for key in ("room_median_sha256", "round_id", "answers_median")}


#: An 8-bin log axis across a band. Its bins are ~1/4 octave apart, so a Q=2.0
#: filter sitting at a log midpoint is sampled only on its shoulders.
_SPARSE_GRID = [824.35, 1004.89, 1224.98, 1493.27, 1820.31, 2218.99, 2704.97, 3297.4]
_GRID_BAND = (824.35, 3297.4)


@pytest.mark.parametrize("supplied, dense", [(_SPARSE_GRID, False), ([800.0 + 3.0 * i for i in range(900)], True)])
def test_the_composed_grid_is_the_denser_of_the_supplied_axis_and_the_sweep(supplied, dense):
    in_band = [f for f in supplied if _GRID_BAND[0] <= f <= _GRID_BAND[1]]
    grid = composed_grid(_GRID_BAND, supplied)
    assert list(grid) == (pytest.approx(in_band) if dense else pytest.approx(list(np.geomspace(*_GRID_BAND, 512))))


@pytest.mark.parametrize("sides", [
    pytest.param({"mono": _TAPER}, id="mono"),
    pytest.param({"left": _TAPER, "right": [{"freq": 320.0, "q": 8.0, "gain": 4.0}]}, id="stereo"),
])
def test_the_taper_advisory_is_one_per_side_at_its_own_worst_bin(sides):
    """A composed boost open at the ceiling: each side is reported once, at the bin where its
    composed response sits furthest over the tapered cap, with that bin's response and cap."""
    median = read_room_median(_room_median(dip_hz=250.0))
    prescription = read_room_prescription(_document(sides=sides), room_median=median,
                                          room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=tuple(sides))
    preview = preview_room_prescription(_document(sides=sides), room_median=median,
                                        room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=tuple(sides))
    taper = {entry.at["side"]: entry for entry in prescription.advisories if entry.code == TAPER_VIOLATED}
    assert set(taper) == set(sides)
    for side, entry in taper.items():
        freq = entry.at["freq_hz"]
        composed = 20.0 * np.log10(np.abs(chain_response(sides[side], np.array([freq]))))[0]
        assert (entry.value, entry.limit, entry.unit) == (
            pytest.approx(composed), pytest.approx(float(boost_cap_db(freq, CEILING_HZ))), "dB")
        assert entry.value - entry.limit == pytest.approx(-min(preview["sides"][side]["boost_margin_db"]))
        assert entry.value - entry.limit > ROOM_COMPOSED_TOLERANCE_DB
    if len(sides) == 2:
        assert taper["left"].at["freq_hz"] != taper["right"].at["freq_hz"]


@pytest.mark.parametrize("sides,disclosed", [
    pytest.param({"mono": [{"freq": WIDE_SPREAD_HZ, "q": 3.0, "gain": -8.0}]}, {("mono", 0)},
                 id="cut_past_what_the_spread_supports"),
    pytest.param({"mono": [{"freq": 277.0, "q": 1.0, "gain": -6.0}]}, {("mono", 0)},
                 id="wide_cut_still_open_at_the_ceiling"),
    pytest.param({side: [{"freq": 277.0, "q": 1.0, "gain": -3.0}, {"freq": 282.0, "q": 8.0, "gain": -2.0}]
                  for side in ("left", "right")}, {("left", 0), ("right", 0)},
                 id="only_the_filter_cutting_where_the_side_is_past_the_floor"),
])
def test_a_cut_past_the_spread_floor_is_disclosed_not_refused(sides, disclosed):
    prescription = read_room_prescription(
        _document(sides=sides), room_median=read_room_median(_room_median()),
        room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=tuple(sides))
    assert room_prescription_to_candidate_fields(prescription)["room_correction"]["sides"] == sides
    receipt = prescription.to_dict()["sides"]
    beyond = {(side, position): entry.pop("cut_beyond_spread_db")
              for side, entries in receipt.items() for position, entry in enumerate(entries)
              if "cut_beyond_spread_db" in entry}
    assert set(beyond) == disclosed and all(value > 0.0 for value in beyond.values())
    assert receipt == sides


@pytest.mark.parametrize("preview", [False, True])
def test_room_check_requires_a_set_on_a_two_set_round(tmp_path, capsys, preview):
    root = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=root)
    round_dir = bank_seat_round(tmp_path)
    groups = [manifest_set([], set_id=f"set-{i}") for i in range(2)]
    for index, group in enumerate(groups):
        group["capture_basis"]["candidate_id"] = f"candidate-{index}"
    write_manifest(round_dir, program="room", groups=groups)
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": base.fingerprint,
                                "rationale": "room", "sections": {"room": _document()}}))
    assert tune.main(["check", str(path), "--round", str(round_dir), "--root", str(root),
                      *(["--preview"] if preview else [])]) == 1
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], answer["evidence"]["section"]) == ("set_required", "room")
    assert answer["next"][0]["call"] == tune_call("facts", "--round", round_dir.name, installed=True)
    assert answer["evidence"]["sets"] == [{"set_id": f"set-{i}", "candidate_id": f"candidate-{i}",
                                                    "role": "summed", "take_count": 0} for i in range(2)]
    # A start both sets share names neither: the refusal lists them to pick from.
    assert tune.main(["check", str(path), "--round", str(round_dir), "--root", str(root), "--set", "set-"]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert (refused["code"], refused["evidence"]["matches"]) == (ID_AMBIGUOUS, ["set-0", "set-1"])
    assert refused["next"][0]["call"] == tune_call("facts", "--round", round_dir.name, installed=True)


@pytest.mark.parametrize("named_set", [False, True])
@pytest.mark.parametrize("named_by", ["bank", "bundle"])
def test_a_banked_round_that_banked_no_room_says_so(tmp_path, capsys, monkeypatch, named_by, named_set):
    """A room view run after the bank is not the round's evidence (ADR-0371)."""
    base_is(monkeypatch, _candidate())
    root = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=root)
    round_dir = bank_seat_round(tmp_path)
    (round_dir / "packet.json").write_text(json.dumps({"schema": ROUND_PACKET_SCHEMA, "room": []}))
    (round_dir / "room.json").write_text(json.dumps({"median": _room_median()}))
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": base.fingerprint,
                                "rationale": "room", "sections": {"room": _document()}}))
    named = str(round_dir if named_by == "bank" else round_inputs(round_dir).session_dir)
    flags = ["--set", resolve_set(round_inputs(round_dir)).set_id] if named_set else []
    assert tune.main(["schema", "room", "--round", named, *flags]) == 0
    served = json.loads(capsys.readouterr().out)
    assert (served["status"], served["reason"]) == ("unavailable", ROOM_NOT_BANKED)
    assert tune.main(["check", str(path), "--round", named, "--root", str(root), *flags]) == 1
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], answer["evidence"]["section"], answer["next"][0]["call"]) == (
        ROOM_NOT_BANKED, "room", program_call(*NEXT_CALLS[ROOM_NOT_BANKED][0], installed=True))


def test_a_multi_set_round_that_banks_no_room_is_not_asked_for_a_set(tmp_path, capsys, monkeypatch):
    """A speaker round's sets bank no room view, so there is none to name."""
    base_is(monkeypatch, _candidate())
    round_dir = bank_seat_round(tmp_path)
    write_manifest(round_dir, program="speaker", groups=[manifest_set([], set_id=f"set-{i}") for i in range(2)])
    (round_dir / "packet.json").write_text(json.dumps({"schema": ROUND_PACKET_SCHEMA, "room": []}))
    assert tune.main(["schema", "room", "--round", str(round_dir)]) == 0
    served = json.loads(capsys.readouterr().out)
    assert (served["status"], served["reason"]) == ("unavailable", ROOM_NOT_BANKED)


def _bank_room_round(tmp_path: Path, *, split: int | None = None) -> Path:
    """An in-room base round banked for real, so each view is filed as the bank files it. With ``split``,
    its seat takes are two sets: the first ``split`` takes, and the rest."""
    source = bank_seat_round(tmp_path / "source")
    inputs = round_inputs(source)
    rows = [(row.path, record) for row, record in measurement_documents(inputs.session_dir)]
    write_manifest(source, program="room", groups=[
        manifest_set(members, set_id=None if split is None else f"set-{number}", cleared_layers=IN_ROOM_CLEARED)
        for number, members in enumerate([rows] if split is None else [rows[:split], rows[split:]])])
    mark_state(inputs.session_dir, "applied")
    absent = {name: tmp_path / "absent" / name for name in (
        "design_draft_path", "applied_profile_path", "repeat_floor_path", "declared_geometry_path")}
    return bank_round(inputs.session_dir, campaign_root=tmp_path / "bank", view_runner=run_bookkeeping, **absent).path


def _banked_room_views(bank: Path, view: str = "room") -> dict[str, Path]:
    """Each set's ``view`` file, by the file the bank's own index names."""
    packet = json.loads((bank / "packet.json").read_text())
    return {row["set_id"]: Path(row["out"]) for row in packet["artifacts"]["room_views"]
            if row["view"] == view and row["status"] == "written"}


def _rerun(capsys: pytest.CaptureFixture[str], bank: Path, view: str, *flags: str) -> Path:
    """Re-run ``view`` on ``bank`` and where it filed its answer."""
    assert tune.main(["view", view, "--round", str(bank), *flags]) == 0
    return Path(json.loads(capsys.readouterr().out)["out"])


def _prescribe(tmp_path: Path, capsys: pytest.CaptureFixture[str], bank: Path, argv: list[str], sha: str,
               sections: dict[str, Any] | None = None) -> tuple[int, Any]:
    """One ``jts-tune`` document call on ``bank`` with ``sections``, else a room document answering
    ``sha``, a fresh base candidate beside it: its exit code and answer."""
    root = tmp_path / f"candidates {len(list(tmp_path.glob('candidates *')))}"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=root)
    path = tmp_path / f"{root.name}.json"
    path.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": base.fingerprint, "rationale": "room",
                                "sections": sections or {"room": _document(filters=[], sha256=sha)}}))
    code = tune.main([argv[0], str(path), "--round", str(bank), "--root", str(root), *argv[1:]])
    return code, json.loads(capsys.readouterr().out)


def test_a_one_set_room_round_is_filed_and_served_by_its_set_whether_it_is_named_or_not(tmp_path, capsys):
    """The bank files a one-set round's room views under no set name, and the round's set names them
    all the same: a re-run of room or room-grade files where the bank does, and check, its preview,
    save and room-grade answer with --set and without, as a bass document's preview does (ADR-0421)."""
    bank = _bank_room_round(tmp_path)
    (set_id, view), = _banked_room_views(bank).items()
    assert view.name == "room.json"
    (_, grade), = _banked_room_views(bank, "room-grade").items()
    for name, filed in (("room", view), ("room-grade", grade)):
        for flags in ([], ["--set", set_id]):
            assert _rerun(capsys, bank, name, *flags) == filed
    sha = json.loads(view.read_text())["room_median_sha256"]
    for argv in (["check", "--preview"], ["check", "--detail"], ["save", "--detail"]):
        for flags in ([], ["--set", set_id]):
            code, answer = _prescribe(tmp_path, capsys, bank, [*argv, *flags], sha)
            assert code == 0, answer
            assert answer["subject"]["set_id"] == set_id
            if "--preview" not in argv:
                assert answer["packet_contracts"]["contract_current"] is True
    for flags in ([], ["--set", set_id]):
        code, answer = _prescribe(tmp_path, capsys, bank, ["check", "--preview", *flags], sha,
                                  sections={"bass": _bass_descriptor().payload()})
        assert code == 0, answer
        preview = json.loads(Path(answer["out"]).read_text())["preview"]
        assert (answer["subject"]["set_id"], preview["room_median_sha256"]) == (set_id, sha)


def test_a_two_set_room_round_is_filed_and_served_by_the_set_named_and_asks_for_one_when_none_is(tmp_path, capsys, monkeypatch):
    base_is(monkeypatch, _candidate())
    bank = _bank_room_round(tmp_path, split=3)
    views = _banked_room_views(bank)
    shas = {set_id: json.loads(view.read_text())["room_median_sha256"] for set_id, view in views.items()}
    assert len(set(shas.values())) == 2
    served = {}
    for set_id, sha in shas.items():
        assert _rerun(capsys, bank, "room", "--set", set_id) == views[set_id]
        code, answer = _prescribe(tmp_path, capsys, bank, ["check", "--preview", "--set", set_id], sha)
        assert code == 0, answer
        served[set_id] = json.loads(Path(answer["out"]).read_text())["preview"]["room_median_sha256"]
        assert tune.main(["schema", "room", "--round", str(bank), "--set", set_id]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "available"
    assert served == shas
    assert tune.main(["schema", "room", "--detail", "--round", str(bank)]) == 0
    served_room = json.loads(capsys.readouterr().out)["contract"]
    assert (served_room["status"], served_room["reason"]) == ("unavailable", SET_REQUIRED)
    code, refused = _prescribe(tmp_path, capsys, bank, ["check"], next(iter(shas.values())))
    assert (code, refused["code"]) == (1, SET_REQUIRED)
    assert served_room["detail"]["sets"] == refused["evidence"]["sets"]
    assert {row["set_id"] for row in served_room["detail"]["sets"]} == set(shas)
    # The short answer keeps why the room is unavailable, writes no example, and names the call that lists the sets.
    assert tune.main(["schema", "room", "--round", str(bank)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert (short["status"], short["detail"], "example" in short) == ("unavailable", served_room["detail"], False)
    assert [entry["call"] for entry in short["next"]] == [tune_call("facts", "--round", bank.name, installed=True)]
    assert tune.main(["schema", "--round", str(bank)]) == 0
    assert not any(" room " in entry["call"] + " " for entry in json.loads(capsys.readouterr().out)["next"])
    code, answer = _prescribe(tmp_path, capsys, bank, ["check", "--set", next(iter(shas))[:6]], next(iter(shas.values())))
    assert code == 0, answer
    assert (answer["subject"]["set_id"], answer["contract_current"]) == (next(iter(shas)), True)


@pytest.mark.parametrize("filters,code", [
    ([], None), (ACCEPTED_FILTERS, None), ([{"freq": 277.0, "q": 1.0, "gain": -6.0}], None),
    ([{"freq": NULL_HZ, "q": 1.0, "gain": 3.0}], None),
    ([{"freq": WIDE_SPREAD_HZ, "q": 3.0, "gain": -10.0}], None),
    ([{"freq": MODE_HZ, "q": 0.0, "gain": -1.0}], None),
    ([{"freq": MODE_HZ, "q": "1.0", "gain": -1.0}], "filter_malformed"),
    ([{"freq": MODE_HZ, "q": 1.0, "gain": 20000.0}], "filter_malformed"),
])
def test_room_preview_reports_margins_and_residual_without_banking(tmp_path, capsys, filters, code):
    root = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=root)
    round_dir = bank_seat_round(tmp_path)
    median = _room_median()
    median["median_db"] = [db - 30.0 for db in median["median_db"]]
    median["set_id"] = write_manifest(round_dir, program="room", cleared_layers=IN_ROOM_CLEARED)["sets"][0]["set_id"]
    (round_dir / "room.json").write_text(json.dumps({"median": median}))
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps({"kind": "jts_prescription", "schema": 1, "base": base.fingerprint,
                                "rationale": "room", "sections": {"room": _document(
                                    filters=filters, sha256=room_median_sha256(median))}}))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert tune.main(["check", str(path), "--round", str(round_dir), "--root", str(root), "--preview"]) == (1 if code else 0)
    answer = json.loads(capsys.readouterr().out)
    out = Path(answer.get("out", tmp_path))
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p != out}
    if code:
        assert answer["code"] == code
        return
    assert "ok" not in answer and answer["banked"] is answer["adopted"] is False
    preview = json.loads(out.read_text())["preview"]
    befores = [row.pop("residual_rms_db_before") for row in answer["summary"]["sides"].values()]
    assert answer["summary"] == preview["summary"] and all(isinstance(db, float) for db in befores)
    response = 20 * np.log10(np.abs(chain_response(filters, np.array(preview["freqs_hz"]))))
    side = preview["sides"]["mono"]
    np.testing.assert_allclose(side["composed_db"], response, atol=1e-10)
    np.testing.assert_allclose(side["cut_margin_db"], response - preview["cut_floor_db"], atol=1e-10)
    np.testing.assert_allclose(side["boost_margin_db"], preview["boost_cap_db"] - response, atol=1e-10)
    value = read_room_median(median)
    assert preview["residual"]["freqs_hz"] == median["freqs_hz"]
    assert preview["residual"]["level_reference_db"] == value.level_reference_db
    np.testing.assert_allclose(preview["residual"]["sides"]["mono"],
                               value.median_db + 20 * np.log10(np.abs(chain_response(filters, value.freqs_hz))), atol=1e-10)
    band_hz = [value.band_hz[0], value.ceiling_hz]
    spread = spread_rms_db(median["spread_db"], median["freqs_hz"], band_hz=band_hz)
    residual = spread_rms_db(preview["residual"]["sides"]["mono"], median["freqs_hz"], band_hz=band_hz)
    assert preview["summary"] == {
        "band_hz": band_hz, "spatial_support": spatial_support(value.n_positions),
        "seat_spread_rms_db": pytest.approx(spread),
        "sides": {"mono": {"residual_rms_db": pytest.approx(residual), "under_seat_spread": residual < spread}},
    }
    # The two numbers a model judges by without the file: the worst residual and the largest change, in band.
    inside = (np.array(median["freqs_hz"]) >= band_hz[0]) & (np.array(median["freqs_hz"]) <= band_hz[1])
    # The residual is level-normalised already: no second level offset.
    off = np.array(preview["residual"]["sides"]["mono"])
    worst = np.flatnonzero(inside)[np.argmax(np.abs(off[inside]))]
    assert answer["extremes"]["mono"]["largest_residual"] == {
        "db": pytest.approx(off[worst], abs=0.01), "hz": pytest.approx(median["freqs_hz"][worst], abs=0.1)}
    change = answer["extremes"]["mono"]["largest_change"]
    assert band_hz[0] <= change["hz"] <= band_hz[1] and abs(change["db"]) <= np.max(np.abs(response)) + 0.01


def test_a_room_preview_without_a_seat_spread_says_why():
    median = _room_median()
    median.update(n_positions=1, positions=median["positions"][:1])
    preview = preview_room_prescription(_document(filters=[]), room_median=read_room_median(median),
                                        room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=SIDES)
    summary = preview["summary"]
    assert (summary["seat_spread_rms_db"], summary["spatial_support"]["reason"]) == (None, REASON_TOO_FEW_POSITIONS)
    assert summary["sides"]["mono"]["under_seat_spread"] is None


def test_an_accepted_set_becomes_the_candidates_room_peqs():
    """The one path that must work end to end: what the door admits is what
    the emitter is handed, through the candidate's own second check."""
    prescription = _read(_document())
    assert prescription is not None
    assert prescription.prescription_class == "boost"
    assert prescription.boost_db_total == prescription.level_cost_db == 4.0
    assert [finding.admitted for finding in prescription.admissions] == [True]

    fields = room_prescription_to_candidate_fields(prescription)
    candidate = _candidate(room_correction=fields["room_correction"])
    assert candidate_room_peqs(candidate) == tuple(
        PeqFilter(freq=entry["freq"], q=entry["q"], gain=entry["gain"])
        for entry in ACCEPTED_FILTERS
    )
    assert candidate.room_correction["basis"]["round_id"] == "round-7"
    assert candidate.room_correction["ceiling_hz"] == CEILING_HZ


@pytest.mark.parametrize("freq_hz,coverage_floor_hz", [(25.0, 30.0), (55.0, 30.0), (55.0, 20.0)])
def test_room_prescription_and_preview_follow_the_measured_floor(tmp_path, freq_hz, coverage_floor_hz):
    bundle = round_inputs(bank_seat_round(tmp_path)).session_dir
    takes = tuple(replace(take, band_hz=(30.0, take.band_hz[1])) for take in select_seat_takes(bundle).takes)
    raw = room_median(takes, room_ceiling(None))
    if coverage_floor_hz != 30.0:
        # A grid that claims to start below the evidence is not this round's median.
        raw["coverage_hz"][0] = coverage_floor_hz
        with pytest.raises(RoomPrescriptionRefused) as excinfo:
            read_room_median(raw)
        assert excinfo.value.reason == ROOM_MEDIAN_UNAVAILABLE
        return
    document = _document(filters=[{"freq": freq_hz, "q": 3.0, "gain": -2.0}])
    accepted = _read(document, raw)
    assert accepted.band_hz == tuple(raw["coverage_hz"])
    assert list(accepted.sides["mono"]) == document["sides"]["mono"]
    assert [(entry.code, entry.limit) for entry in accepted.advisories] == (
        [(FILTER_OUTSIDE_REGION, 30.0)] if freq_hz < 30.0 else [])
    preview = preview_room_prescription(document, room_median=read_room_median(raw),
                                        room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=SIDES)
    assert preview["freqs_hz"][0] == preview["residual"]["freqs_hz"][0] == 30.0
    assert preview["freqs_hz"][-1] == raw["ceiling_hz"]


@pytest.mark.parametrize("verb", ["check", "save"])
@pytest.mark.parametrize("measured_base", [None, "same", "different"])
def test_document_room_section_uses_selected_median_and_keeps_basis(tmp_path, capsys, verb, measured_base):
    root = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=root)
    round_dir = bank_seat_round(tmp_path)
    set_id = write_manifest(round_dir, program="room")["sets"][0]["set_id"]
    median = _room_median()
    basis = {} if measured_base is None else {
        "candidate_id": base.fingerprint if measured_base == "same" else "another-speaker-tune",
        "graph_fingerprint": "played-graph",
    }
    median["evidence"] = {"basis": basis, "take_ids": [p["id"] for p in median["positions"]]}
    room_path = set_view_out(round_inputs(round_dir), "room.json", set_id)
    room_path.write_text(json.dumps({"median": median, "incumbent": {"round_id": "old"}}))
    document = tmp_path / "prescription.json"
    document.write_text(json.dumps({
        "kind": "jts_prescription", "schema": 1, "base": base.fingerprint, "rationale": "room",
        "sections": {"room": _document(sha256=room_median_sha256(median))},
    }))
    args = [verb, str(document), "--detail", "--round", str(round_dir), "--set", set_id, "--root", str(root)]
    assert tune.main(args) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["resolution"]["room"] == "document"
    assert len(banked_candidates(root=root)) == (1 if verb == "check" else 2)
    if verb == "check":
        room = answer["sections"]["room"]
        assert room["kind"] == ROOM_PRESCRIPTION_KIND
        assert room["sides"]["mono"] == ACCEPTED_FILTERS
        assert room["measured_basis"] == basis
    else:
        child = find_banked_candidate(answer["candidate_fingerprint"], root=root).candidate
        assert candidate_room_peqs(child) == tuple(PeqFilter(**entry) for entry in ACCEPTED_FILTERS)
        assert child.room_correction["basis"]["round_id"] == round_dir.name
        assert child.analysis["room_source"]["measured_basis"] == basis
        assert "base_match" not in child.analysis["room_source"]
        assert child.analysis["measurement_status"] == "unmeasured"


@pytest.mark.parametrize("n_positions,gain,count,legacy,discloses", [
    (1, -9.0, 1, False, True),
    (1, -9.0, 1, True, True),
    (3, -9.0, 1, False, False),
    (1, -6.0, 1, False, False),
    (1, -4.0, 2, False, True),
    (3, -4.0, 2, False, False),
])
def test_the_producers_spatial_support_sets_the_disclosed_cut_floor(tmp_path, n_positions, gain, count, legacy, discloses):
    round_dir = bank_seat_round(tmp_path, magnitudes_db=[np.full(SEAT_GRID_HZ.shape, -30.0)] * n_positions)
    bundle_dir = round_inputs(round_dir).session_dir
    document = room_median(select_seat_takes(bundle_dir).takes, room_ceiling(None))
    if legacy:
        document.pop("spatial_support", None)
        document["spread_db"] = [0.0] * len(document["freqs_hz"])
    median = read_room_median(document)

    assert median.n_positions == document["n_positions"] == n_positions
    assert (median.spread_db is None) is (n_positions == 1)
    assert median.level_reference_db == pytest.approx(-30.0)
    assert np.allclose(median.median_db, 0.0)
    assert median.freqs_hz[0] >= ROOM_FLOOR_HZ and median.freqs_hz[-1] <= median.ceiling_hz
    proposal = _document(filters=[{"freq": MODE_HZ, "q": 3.0, "gain": gain}] * count)
    accepted = _read(proposal, document)
    assert accepted is not None
    assert list(accepted.sides["mono"]) == proposal["sides"]["mono"]
    # One position earns only the -6 dB envelope floor; three earn the -10 dB one.
    beyond = [entry.get("cut_beyond_spread_db") for entry in accepted.to_dict()["sides"]["mono"]]
    assert beyond == [pytest.approx(-6.0 - gain * count, abs=0.01) if discloses else None] * count


_CUT = {"freq": MODE_HZ, "q": 3.0, "gain": -2.0}


@pytest.mark.parametrize("filters,expected", [
    ([], []),
    ([{**_CUT, "biquad_type": "Peaking", "freq": 33, "q": 3, "gain": -2}], [_CUT]),
    ([_CUT, {**_CUT, "freq": 60.0}], [_CUT, {**_CUT, "freq": 60.0}]),
    ("Peaking", SIDE_MALFORMED),
    ({"0": _CUT}, SIDE_MALFORMED),
    (["junk"], "filter_malformed"),
    ([{k: v for k, v in _CUT.items() if k != "gain"}], "filter_malformed"),
    ([{**_CUT, "biquad_type": None}], "filter_malformed"),
    ([{**_CUT, "biquad_type": "Lowshelf"}], "filter_malformed"),
    ([{**_CUT, "role": "woofer"}], "filter_malformed"),
    ([{**_CUT, "q": "3"}], "filter_malformed"),
    ([{**_CUT, "gain": True}], "filter_malformed"),
    ([{**_CUT, "freq": 10**400}], "filter_malformed"),
    ([{**_CUT, "freq": 0.0}], "filter_malformed"),
    ([_CUT] * 9 + ["junk"], "filter_malformed"),
])
def test_the_room_filter_list_parses_to_this_or_refuses_with_this_code(filters, expected):
    if isinstance(expected, str):
        with pytest.raises(RoomPrescriptionRefused) as excinfo:
            _read(_document(filters=filters))
        assert excinfo.value.reason == expected
    else:
        accepted = _read(_document(filters=filters))
        assert [list(f.items()) for f in accepted.sides["mono"]] == [list(f.items()) for f in expected]
