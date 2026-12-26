# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune facts``: a banked round's facts per stage, selected from its stored packet (ADR-0460)."""

from __future__ import annotations

import asyncio
import json
import shlex
from pathlib import Path
from typing import Any, Callable

import pytest

from jasper.active_speaker.run import stops
from jasper.active_speaker.plan import programs
from jasper.active_speaker.takes.bundle import mark_state
from jasper.active_speaker.takes.round_inputs import take_artifact_path
from jasper.active_speaker.takes.index import measurement_documents
from jasper.active_speaker.takes.round_inputs import DESIGN_DRAFT_FILENAME, PACKET_FILENAME, named_set_id, resolve_set, round_inputs
from jasper.active_speaker.rounds.bank import bank_round
from jasper.active_speaker.rounds.bookkeeping import run_bookkeeping
from jasper.active_speaker.bass.fit import bass_enclosures, take_alignment
from jasper.active_speaker.bass.evidence import qualified_bands
from jasper.active_speaker.rounds.facts import BASS_FIT_ASSUMES_SEALED, SHORT_ID_CHARS, round_facts
from jasper.active_speaker.takes.manifest import RUN_MANIFEST_FILENAME
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.bass_extension.dynamic import LINKWITZ_Q_MAX
from jasper.cli import tune
from jasper.cli._refusal import EXIT_OK, EXIT_REFUSED, EXIT_UNREADABLE, tune_answers
from jasper.cli.round_views import main as round_views
from jasper.cli.round_views._common import expand_ids
from jasper.platform.id_prefix import ID_AMBIGUOUS
from tests.active_speaker_fixtures import mono_output_topology, standard_design_draft
from tests.crossover_v2_banked_round import bank_measure_round, bank_round_beside
from tests.run_manifest_fixture import manifest_set, write_manifest
from tests.test_crossover_v2_candidate_republish import _publish, _two_sharing_a_start
from tests.test_crossover_v2_round_frequency_view import summed_capture_bundle as summed_capture_bundle
from tests.test_round_views_bass_alignment import _bass_take as _bass_record, _box_db
from tests.test_round_views_rear import banked_candidates as banked_candidates, packet_of, rear_round
from tests.test_speaker_fit import speaker_round as speaker_round
from jasper.active_speaker import state_paths

#: The most a short answer may be on a real round (ADR-0460 §3 aims each verb below 2,000 tokens).
SHORT_BYTES = 8000
_INSTALLED = f"sudo {BIN}/{TUNE} "


@pytest.fixture
def speaker(speaker_round, tmp_path) -> Path:
    """A banked speaker round whose packet fits each driver, with a timing set no view takes."""
    root, record, *_ = speaker_round
    inputs = round_inputs(root)
    row = next(row for row, _ in measurement_documents(inputs.session_dir) if row.phase == "measure")
    groups = []
    for role in ("summed", "woofer", "tweeter", "timing"):
        group = manifest_set([(row.path, record)], set_id=f"{role}-set")
        group["capture_basis"].update(role="summed" if role == "timing" else role)
        if role == "timing":
            group["capture_basis"]["graph_scope"] = "timing"
        groups.append(group)
    write_manifest(root, groups=groups)
    mark_state(inputs.session_dir, "applied")
    return bank_round_beside(inputs.session_dir, campaign_root=tmp_path / "bank", design_draft_path=root / "design-draft.json", view_runner=run_bookkeeping).path


@pytest.fixture
def in_room(request, tmp_path) -> Path:
    """A banked in-room round: one seat set filed as the room view and the bass view (ADR-0429)."""
    plan = stops.request_for_preset(programs.run_preset("room/seat"))
    cleared, = {stops.played_layers(stop) for stop in plan.stops}
    session, _, _, bank = request.getfixturevalue("summed_capture_bundle")
    records = []
    for index, stop in enumerate(plan.stops):
        record_id = asyncio.run(bank(
            f"seat-{index}", phase="lateral", measurement_purpose="room", gating_applied=False,
            pose_kind=stop.pose.kind, seat_offset_m=stop.pose.seat_offset_m, vertical_deg=0, mark_distance_m=1.0,
        ))
        records.append((record_id, json.loads(take_artifact_path(session, record_id).read_text())))
    write_manifest(session, program="room/seat",
                   groups=[{**manifest_set(records, set_id="base", cleared_layers=cleared), "base": True}])
    mark_state(session, "applied")
    return bank_round(session, campaign_root=tmp_path / "bank", view_runner=run_bookkeeping).path


@pytest.fixture
def rear(banked_candidates, tmp_path) -> Path:
    root = rear_round(tmp_path)
    packet_of(root)
    return root


_ROUND_OF = {"speaker": "speaker", "room": "in_room", "bass": "in_room", "rear": "rear"}


def _stored(root: Path) -> dict[str, Any]:
    return json.loads((root / PACKET_FILENAME).read_text())


def _parses(call: str) -> None:
    assert call.startswith(_INSTALLED)
    tune.build_parser(resolve_rounds=False).parse_args(shlex.split(call.removeprefix(_INSTALLED)))


@pytest.mark.parametrize("stage", ["speaker", "room", "bass", "rear"])
def test_each_stage_answers_short_with_units_and_calls_that_parse(request, stage):
    root = request.getfixturevalue(_ROUND_OF[stage])
    answer = round_facts(_stored(root), banked_at=1.0e9, stage=stage)

    assert len(json.dumps(answer, separators=(",", ":"))) <= SHORT_BYTES
    assert {"round", "applied", "sets", "stage", "facts", "missing", "next"} <= answer.keys()
    assert answer["stage"] == stage and answer["round"]["banked_at"] == "2001-09-09T01:46:40Z"
    assert all(len(row["id"]) <= SHORT_ID_CHARS for row in answer["sets"])
    assert len(answer["next"]) <= 3
    for call in [*(entry["call"] for entry in answer["next"]), *(entry["call"] for entry in answer["missing"])]:
        _parses(call)
    facts = answer["facts"]
    if stage == "speaker":
        assert {"woofer", "tweeter"} <= facts["roles"].keys()
        assert {"trusted_floor_hz", "gate_ms", "band_means_db"} <= facts["roles"]["woofer"].keys()
        assert {"repeat_spread_db", "repeat_spread_reason"} & facts["roles"]["woofer"].keys()
        assert {"filters", "residual_rms_db", "residual_max_db", "position_spread_db", "trim_db"} <= answer["default"]["woofer"].keys()
        assert ["schema", "topology"] in [entry["call"].split()[2:4] for entry in answer["next"]]
    elif stage == "room":
        room, = facts["rooms"]
        assert room["median"]["columns"] == ["hz", "median_db", "spread_db"] and 0 < len(room["median"]["rows"]) <= 31
        assert isinstance(room["room_median_sha256"], str) and isinstance(room["spread_rms_db"], float)
    elif stage == "bass":
        assert facts["takes"] and all(len(take["response"]["rows"]) <= 10 for take in facts["takes"])
        assert all({"weakest_snr", "worst_h2", "worst_h3", "sweep_band_hz"} <= take.keys() for take in facts["takes"])
    else:
        comparison, = facts["comparisons"]
        assert comparison["candidates"] and {"band_hz", "repeat_spread_db", "reference"} <= comparison.keys()
    detail = round_facts(_stored(root), banked_at=None, stage=stage, detail=True)["detail"]
    if stage == "bass":
        assert all(not {"record", "frequency_curve"} & take.keys() for entry in detail["bass"] for take in entry["takes"])
    assert detail
    assert all(_is_db(value) for key, value in _items(answer) if key.endswith("_db"))


def _items(node: Any):
    """Each ``(key, value)`` pair at any depth of ``node``."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from _items(value)
    elif isinstance(node, list):
        for value in node:
            yield from _items(value)


def _is_db(value: Any) -> bool:
    """A ``_db`` key holds dB: a number, ``None``, or numbers keyed or listed."""
    if isinstance(value, dict):
        return all(_is_db(one) for one in value.values())
    if isinstance(value, list):
        return all(_is_db(one) for one in value)
    return value is None or isinstance(value, (int, float)) and not isinstance(value, bool)


def _speaker_series(packet: dict, role: str) -> dict:
    return next(row for row in packet["series"] if row["role"] == role and row["selected"] and row["window"] == "gated")


#: A fact the answer holds and the packet's own value of it, per stage.
_SAME: list[tuple[str, Callable[[dict], Any], Callable[[dict], Any]]] = [
    ("speaker", lambda a: a["facts"]["roles"]["woofer"]["trusted_floor_hz"],
     lambda p: round(_speaker_series(p, "woofer")["trusted_floor_hz"], 2)),
    ("speaker", lambda a: a["facts"]["roles"]["tweeter"]["take"], lambda p: _speaker_series(p, "tweeter")["take_id"]),
    ("speaker", lambda a: a["default"]["tweeter"]["residual_rms_db"],
     lambda p: round(next(f for f in p["fits"] if f["role"] == "tweeter")["residual_rms_db"], 2)),
    ("speaker", lambda a: a["default"]["woofer"]["filters"],
     lambda p: len(next(f for f in p["fits"] if f["role"] == "woofer")["filters"])),
    ("room", lambda a: a["facts"]["rooms"][0]["spread_rms_db"], lambda p: round(p["room"][0]["spread_rms_db"], 2)),
    ("room", lambda a: a["facts"]["rooms"][0]["room_median_sha256"], lambda p: p["room"][0]["room_median_sha256"]),
    ("room", lambda a: a["facts"]["rooms"][0]["n_seats"], lambda p: p["room"][0]["median"]["n_positions"]),
    ("bass", lambda a: [take["take"] for take in a["facts"]["takes"]],
     lambda p: [take["record"]["take_id"] for take in p["bass"][0]["takes"]]),
    ("bass", lambda a: a["facts"]["takes"][0]["sweep_band_hz"], lambda p: p["bass"][0]["takes"][0]["sweep_band_hz"]),
    ("rear", lambda a: a["facts"]["comparisons"][0]["band_hz"],
     lambda p: [round(hz, 2) for hz in p["rear"][0]["comparison"]["band_hz"]]),
    ("rear", lambda a: [c["role"] for c in a["facts"]["comparisons"][0]["candidates"]],
     lambda p: [c["role"] for c in p["rear"][0]["candidates"]]),
]


@pytest.mark.parametrize("stage,in_answer,in_packet", _SAME)
def test_the_facts_are_the_packets_own_numbers(request, stage, in_answer, in_packet):
    packet = _stored(request.getfixturevalue(_ROUND_OF[stage]))
    assert in_answer(round_facts(packet, banked_at=None, stage=stage)) == in_packet(packet)


def test_the_cli_answers_the_rounds_own_stage_and_refuses_one_it_does_not_hold(speaker, capsys):
    assert tune.main(["facts", "--round", str(speaker)]) == EXIT_OK
    answer = json.loads(capsys.readouterr().out)
    assert (answer["view"], answer["stage"], answer["subject"]) == ("facts", "speaker", {"round_id": speaker.name})

    assert tune.main(["facts", "--round", str(speaker), "--stage", "room"]) == EXIT_REFUSED
    refused = json.loads(capsys.readouterr().out)
    assert (refused["code"], refused["evidence"]["stages"]) == ("round_stage_not_held", ["speaker"])
    assert [entry["call"] for entry in refused["next"]] == [
        f"{_INSTALLED}facts --round {speaker.name} --stage speaker"]
    for entry in refused["next"]:
        _parses(entry["call"])


def test_every_set_id_facts_prints_names_a_set_a_view_takes(speaker, capsys):
    assert tune.main(["facts", "--round", str(speaker)]) == EXIT_OK
    answer = json.loads(capsys.readouterr().out)
    inputs = round_inputs(speaker)
    printed = {row["id"] for row in answer["sets"]} | {value for key, value in _items(answer) if key == "set"}
    assert printed and "timing-set" not in json.dumps(answer)
    for short in printed:
        assert resolve_set(inputs, named_set_id(inputs, short)).set_id.startswith(short)


def test_a_role_measured_in_a_timing_set_names_the_scope_and_no_id_of_it(speaker):
    packet = _stored(speaker)
    for row in [*packet["series"], *packet["fits"]]:
        if row["role"] == "woofer":
            row.update(set_id="timing-set", take_id="timing-take")
    packet["sets"].append({"set_id": "timing-set", "takes": [{"take_id": "timing-take", "role": "woofer"}]})
    answer = round_facts(packet, banked_at=None, unviewed={"timing-set": "timing"})
    woofer = answer["facts"]["roles"]["woofer"]
    assert (woofer["scope"], {"set", "take"} & woofer.keys()) == ("timing", set())
    assert "timing-set" not in json.dumps(answer) and "timing-take" not in json.dumps(answer)


def _bass_take(take_id: str, corner_hz: float, q: float, capture: str) -> dict[str, Any]:
    """A packet's bass take whose ungated curve is a sealed box of this corner and Q, every bass band qualified."""
    record = _bass_record(take_id, (80.0 + _box_db(corner_hz, q)).tolist())
    curve, = record["curves"]
    return {"record": {"take_id": take_id, "pose_kind": capture}, "frequency_curve": curve,
            "bands": qualified_bands(record)}


@pytest.mark.parametrize("fits,capture,enclosures,spread,limited,advisory", [
    ([(84.0, 1.0), (102.0, 2.8)], "seat", {"woofer": "sealed"},
     {"n_fits": 2, "source_hz": pytest.approx(18.0, abs=0.5), "source_q": pytest.approx(1.8, abs=0.05)}, True, None),
    ([(84.0, 1.5)], "seat", {"woofer": "sealed"}, {"n_fits": 1}, False, None),
    ([(84.0, 1.0)], "bearing", {"woofer": "vented", "woofer:rear": "sealed"}, {"n_fits": 1}, False,
     (["woofer"], ["vented"])),
    ([(84.0, 1.0)], "seat", {}, {"n_fits": 1}, False, ([], ["unknown"])),
], ids=["two seat takes, a sealed box", "a Q on the bound", "one take at the mark, one target vented", "no declared box"])
def test_the_bass_block_carries_each_takes_fit_its_spread_the_q_bound_and_the_box(
        fits, capture, enclosures, spread, limited, advisory):
    takes = [_bass_take(f"b{index}", corner, q, capture) for index, (corner, q) in enumerate(fits)]
    packet = {"round_id": "r", "preset": "room/seat", "bass": [{"set_id": "s", "takes": takes}]}

    facts = round_facts(packet, banked_at=None, stage="bass", enclosures=enclosures)["facts"]

    for row, (corner, q), take in zip(facts["takes"], fits, takes):
        assert row["capture"] == capture
        assert row["fit"] == {key: value for key, value in take_alignment(
            take["record"], take["frequency_curve"], take["bands"]).items()
            if key in ("source_hz", "source_q", "residual_db", "band_hz")}
        assert (row["fit"]["source_hz"], row["fit"]["source_q"]) == (pytest.approx(corner, abs=0.5),
                                                                       pytest.approx(q, abs=0.05))
    alignment = facts["alignment"]
    assert alignment["spread"] == spread
    highest = max(row["fit"]["source_q"] for row in facts["takes"])
    assert alignment.get("limit") == ({"at": "linkwitz_transform.source_q", "value": highest, "limit": LINKWITZ_Q_MAX,
                                       "unit": "Q"} if limited else None)
    assert alignment["enclosure_kind"] == enclosures
    assert alignment.get("advisories") == ([{"code": BASS_FIT_ASSUMES_SEALED, "section": "bass",
                                             "at": {"targets": advisory[0]}, "value": advisory[1], "limit": "sealed"}]
                                           if advisory else None)


def test_a_take_whose_curve_cannot_place_a_corner_names_why_and_counts_in_no_spread():
    take = _bass_take("b0", 84.0, 1.0, "seat")
    take["frequency_curve"] = {**take["frequency_curve"], "trusted_band": None}
    packet = {"round_id": "r", "preset": "room/seat", "bass": [{"set_id": "s", "takes": [take]}]}

    facts = round_facts(packet, banked_at=None, stage="bass")["facts"]

    assert facts["takes"][0]["fit"] == {"reason": "take_curves_not_banked"}
    assert facts["alignment"]["spread"] == {"n_fits": 0}


@pytest.mark.parametrize("cabinet,kind", [(None, "unknown"), ({"enclosure_kind": "vented"}, "vented")])
def test_the_box_is_the_declared_one_of_the_driver_the_bass_boosts(cabinet, kind):
    """The box is the person's to declare: a researched one is not read (``resolve_design_inputs``)."""
    draft = standard_design_draft(mono_output_topology(mode="active_2_way"))
    for driver in draft["driver_research"]["drivers"]:
        driver["cabinet"] = {"enclosure_kind": "sealed"}
    if cabinet:
        draft["manual_settings"] = {"drivers": [{"target_id": "mono:woofer", "role": "woofer", "cabinet": cabinet}]}
    assert bass_enclosures(draft) == {"woofer": kind}


def test_the_cli_reads_the_box_from_the_rounds_banked_declaration(in_room, capsys):
    draft = standard_design_draft(mono_output_topology(mode="active_2_way"))
    draft["manual_settings"] = {"drivers": [{"target_id": "mono:woofer", "role": "woofer",
                                             "cabinet": {"enclosure_kind": "vented"}}]}
    (in_room / DESIGN_DRAFT_FILENAME).write_text(json.dumps(draft))

    assert tune.main(["facts", "--round", str(in_room), "--stage", "bass"]) == EXIT_OK

    assert json.loads(capsys.readouterr().out)["facts"]["alignment"]["enclosure_kind"] == {"woofer": "vented"}


@pytest.mark.parametrize("stage", ["rear", "room"])
def test_a_round_that_banked_nothing_for_its_stage_calls_no_view_and_no_room_fit(request, stage):
    packet = {**_stored(request.getfixturevalue(_ROUND_OF[stage])), stage: []}
    answer = round_facts(packet, banked_at=None, stage=stage, fit_stages=("room",))
    assert [entry["call"].split()[2] for entry in answer["next"]] == ["schema"]
    assert [entry["call"].split()[2] for entry in answer["missing"]] == ["plan"]


def test_a_packet_that_does_not_parse_is_unreadable(speaker, capsys):
    (speaker / PACKET_FILENAME).write_text("{not json")
    assert tune.main(["facts", "--round", str(speaker)]) == EXIT_UNREADABLE
    assert json.loads(capsys.readouterr().out)["code"] == "evidence_unreadable"


def test_the_room_stage_names_the_bass_fit_then_its_own_fit_first(in_room, capsys):
    """The round holds bass takes, and the bass target is chosen before a room fit is accepted."""
    assert tune.main(["facts", "--round", str(in_room), "--stage", "room"]) == EXIT_OK
    calls = [entry["call"] for entry in json.loads(capsys.readouterr().out)["next"]]
    assert calls[:3] == [f"{_INSTALLED}fit bass --round {in_room.name}", f"{_INSTALLED}fit room --round {in_room.name}",
                         f"{_INSTALLED}schema room --round {in_room.name}"]
    for call in calls:
        _parses(call)


def test_a_twelve_character_set_id_from_facts_names_the_set_in_a_view(in_room, capsys):
    assert tune.main(["facts", "--round", str(in_room), "--stage", "room"]) == EXIT_OK
    short = json.loads(capsys.readouterr().out)["facts"]["rooms"][0]["set"]
    assert tune.main(["view", "room", "--round", str(in_room), "--set", short]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["subject"]["set_id"] == _stored(in_room)["room"][0]["set_id"]


@pytest.fixture
def two_of_each(tmp_path, monkeypatch) -> tuple[Path, dict[str, tuple[str, str]]]:
    """A round whose two sets, two takes and two banked tunes each share a start."""
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(state_paths, "sessions_dir", lambda: sessions)
    root = bank_measure_round(tmp_path / "round")
    manifest_path = next(root.rglob(RUN_MANIFEST_FILENAME))
    manifest = json.loads(manifest_path.read_text())
    first = manifest["sets"][0]
    manifest["sets"] = [{**first, "set_id": f"setid-{side}", "takes": [{**first["takes"][0], "take_id": f"takeid-{side}"}]}
                        for side in ("one", "two")]
    manifest_path.write_text(json.dumps(manifest))
    tunes = _two_sharing_a_start()
    for index, candidate in enumerate(tunes):
        _publish(sessions, candidate, bundle=f"bundle{index}")
    return root, {"set": ("setid-one", "setid-two"), "take": ("takeid-one", "takeid-two"),
                  "candidate": tuple(candidate.fingerprint for candidate in tunes)}


@pytest.mark.parametrize("dest,argv", [
    ("set", ["room", "--round", "{round}", "--set", "{start}"]),
    ("take", ["impulse", "--round", "{round}", "--take", "{start}"]),
    ("candidate", ["sweep", "--round", "{round}", "--scope", "round", "--candidate", "{start}"]),
])
@pytest.mark.parametrize("unique", [True, False])
def test_a_view_takes_a_unique_start_of_a_set_take_or_tune_id(two_of_each, capsys, dest, argv, unique):
    root, ids = two_of_each
    one, two = ids[dest]
    shared = next(index for index, (a, b) in enumerate(zip(one, two)) if a != b)
    start = one[:shared + 1] if unique else one[:max(shared, 4)]
    args = tune.build_parser().parse_args(["view", *(word.format(round=root, start=start) for word in argv)])
    if unique:
        assert expand_ids(args) is None and getattr(args, dest) == one
        return
    with tune_answers():
        assert round_views.run(args) == EXIT_REFUSED
    refused = json.loads(capsys.readouterr().out)
    assert (refused["code"], refused["evidence"]["matches"]) == (ID_AMBIGUOUS, sorted([one, two]))


#: A 1/12-octave seat grid, 20-320 Hz, and five seats.
_GRID_HZ = [20.0 * 2 ** (step / 12) for step in range(49)]
_SEATS = 5


def _shape(points: dict[int, float]) -> list[float]:
    return [points.get(index, 0.0) for index in range(len(_GRID_HZ))]


@pytest.mark.parametrize("points, deviations, rows, more", [
    # A 2.9 dB bump is no feature; a 3.0 dB dip four bins wide is, and the boost rule admits it.
    ({5: 2.9, **{index: -3.0 for index in range(9, 13)}}, {}, [(9, -3.0, _SEATS, {"admitted": True})], 0),
    # A smaller extremum inside a larger one's run on its own side is part of it; the peak beside it is not.
    ({20: -8.0, 21: -4.5, 22: -5.0, 23: 5.0}, {}, [(20, -8.0, _SEATS, "dip"), (23, 5.0, _SEATS, None)], 0),
    # A peak counts the seats at least 3 dB above 0 dB that agree with the median within 3 dB.
    ({30: 6.0}, {30: [0.0, 0.0, 0.0, -4.0, 4.0]}, [(30, 6.0, 3, None)], 0),
    # Ten features: the eight largest print and the rest are counted.
    ({4 * (k + 1): (-1) ** k * (4.0 + 0.5 * k) for k in range(10)}, {},
     [(4 * (k + 1), (-1) ** k * (4.0 + 0.5 * k), _SEATS, "dip" if k % 2 else None) for k in range(9, 1, -1)], 2),
], ids=["threshold", "same_side_run", "peak_seats", "eight_rows"])
def test_the_room_features_are_the_medians_extrema(points, deviations, rows, more):
    raw = {"freqs_hz": _GRID_HZ, "median_db": _shape(points), "spread_db": [0.5] * len(_GRID_HZ),
           "ceiling_hz": _GRID_HZ[-1], "ceiling_source": "fallback", "window": "ungated", "n_positions": _SEATS,
           "positions": [{"id": f"seat-{seat}", "deviation_db": _shape(
               {index: offsets[seat] for index, offsets in deviations.items()})} for seat in range(_SEATS)]}
    packet = {"round_id": "r", "preset": "room/seat", "room": [{"set_id": "s", "median": raw}]}
    features = round_facts(packet, banked_at=None, stage="room")["facts"]["rooms"][0]["features"]
    got = [dict(zip(features["columns"], row)) for row in features["rows"]]
    assert [(row["hz"], row["db"], row["seats"]) for row in got] == [
        (round(_GRID_HZ[index], 2), db, seats) for index, db, seats, _ in rows]
    # A peak carries no boost verdict; a dip always does.
    assert ["dip" if boost == "dip" and isinstance(row["boost"], dict) else row["boost"]
            for row, (*_, boost) in zip(got, rows)] == [
        boost for *_, boost in rows]
    assert features["more"] == more
