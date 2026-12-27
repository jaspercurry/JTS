# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The angle-capture seam: {per-driver | summed} x {angles} x {arm | human}."""

from __future__ import annotations

import itertools
import json
from dataclasses import replace
import math
from pathlib import Path

import numpy as np
import pytest
from tests.program_baseline_fixtures import banked_program_baselines  # noqa: F401
from tests.active_speaker_fixtures import FRONT_AND_BEHIND_POSES

from jasper.active_speaker import refusals
from jasper.active_speaker.run import stops as ac
from jasper.active_speaker.plan import programs as mp
from jasper.active_speaker.run.schedule import prepare_plan_captures
from jasper.active_speaker.plan import vocabulary
from jasper.active_speaker.plan.phases import PHASE_LATERAL
from jasper.active_speaker.run.walk import elevation_clause, place_captures, placement
from jasper.active_speaker.plan.vocabulary import MEASURE_KIND_CANDIDATE, MEASURE_KIND_VERIFY
from jasper.active_speaker.plan.spec import MeasureSpec
from jasper.active_speaker.run.capture_source import CaptureBeginDeferred
from jasper.active_speaker.run.position_gate import PositionGate
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.stimulus.program import RoleBand
from jasper.active_speaker.takes.round_inputs import take_artifact_path
from jasper.active_speaker.takes.index import bundle_measurements
from jasper.active_speaker.takes.captures import doc_pose_key
from tests.banked_round import bank_seat_round

def _stops_at(angles_deg, *, mover: str = ac.MOVER_HUMAN,
              regimes=(ac.REGIME_PER_DRIVER, ac.REGIME_SUMMED)) -> ac.AngleCaptureRequest:
    return ac.AngleCaptureRequest(stops=tuple(
        ac.AngleStop(mp.Pose(angle, 0), regime, purpose="speaker")
        for angle in angles_deg for regime in regimes), mover=mover)

_ROLES_BANDS = (
    RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
    RoleBand("tweeter", 1, FrequencyBand(300.0, 20000.0)),
)


@pytest.mark.parametrize(("pose", "role"), [
    (mp.Pose(0, 0), "onax"), (mp.Pose(7, 0), "onax"), (mp.Pose(-22, 0), "offax"),
    # The sideways distance decides: neither the bearing alone nor the height.
    (mp.Pose(7, 0, distance_m=3.0), "offax"), (mp.Pose(0, ac.MAX_ELEVATION_DEG), "onax"),
])
def test_a_placement_is_off_axis_from_30_cm_sideways(pose, role) -> None:
    assert placement(pose).role == role


@pytest.mark.parametrize("bad", [90, -90, 81, -81, 180])
@pytest.mark.parametrize("axis", ["azimuth_deg", "elevation_deg"])
def test_a_stop_refuses_an_unmeasurable_angle(axis: str, bad: int) -> None:
    """The offset is a tangent, so it runs away near 90 degrees."""
    with pytest.raises(vocabulary.CrossoverV2FlowError):
        ac.AngleStop(mp.Pose(**{"azimuth_deg": 0, "elevation_deg": 0, axis: bad}), ac.REGIME_SUMMED, purpose="speaker")


@pytest.mark.parametrize("bad", [7.5, "7", np.float64(22.0), True])
def test_the_one_pose_record_refuses_a_non_whole_degree(bad: object) -> None:
    """No placement is honest finer than a whole degree. See ADR-0366 §1."""
    for axis in ("azimuth_deg", "elevation_deg"):
        with pytest.raises(ValueError):
            mp.Pose(**{"azimuth_deg": 0, "elevation_deg": 0, axis: bad})


def test_empty_and_unknown_requests_are_refused() -> None:
    with pytest.raises(vocabulary.CrossoverV2FlowError, match="at least one stop"):
        ac.AngleCaptureRequest(stops=())
    with pytest.raises(vocabulary.CrossoverV2FlowError, match="mover"):
        ac.AngleCaptureRequest(stops=(ac.AngleStop(mp.Pose(0, 0), ac.REGIME_SUMMED, purpose="speaker"),), mover="robot")
    with pytest.raises(vocabulary.CrossoverV2FlowError, match="regime"):
        ac.AngleStop(mp.Pose(0, 0), "sine", purpose="speaker")


def test_the_mover_changes_no_capture() -> None:
    by_hand, by_arm = (prepare_plan_captures(_stops_at([0, 7, -22], mover=mover), roles_bands=_ROLES_BANDS)
                       for mover in (ac.MOVER_HUMAN, ac.MOVER_ARM))
    assert by_hand == by_arm


@pytest.mark.parametrize(
    "mover, angle_deg, elevation_deg",
    [
        # The arm only ROTATES about the vertical axis, so any rise is past its reach.
        (ac.MOVER_ARM, 0, 1),
        (ac.MOVER_ARM, 22, -10),
        (ac.MOVER_ARM, ac.ARM_ENVELOPE_DEG + 1, 0),
        (ac.MOVER_HUMAN, 0, ac.MAX_ELEVATION_DEG + 1),
        (ac.MOVER_HUMAN, 7, -ac.MAX_ELEVATION_DEG - 1),
    ],
)
def test_a_stop_past_a_movers_reach_on_either_axis_refuses_at_staging(
    mover: str, angle_deg: int, elevation_deg: int,
) -> None:
    with pytest.raises(ac.LateralWalkRefused) as caught:
        ac.AngleCaptureRequest(
            stops=(ac.AngleStop(mp.Pose(angle_deg, elevation_deg), ac.REGIME_PER_DRIVER, purpose="speaker"),),
            mover=mover,
        )
    assert caught.value.reason == refusals.REASON_WALK_OVER_MOVER_ENVELOPE


@pytest.mark.parametrize(
    "elevation_deg",
    [0, 7, -7, ac.MAX_ELEVATION_DEG, -ac.MAX_ELEVATION_DEG],
)
def test_a_person_may_be_asked_to_raise_within_reach(elevation_deg: int) -> None:
    request = ac.AngleCaptureRequest(
        stops=(ac.AngleStop(mp.Pose(22, elevation_deg), ac.REGIME_PER_DRIVER, purpose="speaker"),),
        mover=ac.MOVER_HUMAN,
    )
    capture = prepare_plan_captures(request)[-1]

    assert (capture.spec.position_deg, capture.spec.vertical_deg) == (22, elevation_deg)


@pytest.mark.parametrize("elevation_deg, word", [(10, "ABOVE"), (-10, "BELOW")])
def test_a_raised_pose_gains_exactly_one_elevation_clause(
    elevation_deg: int, word: str,
) -> None:
    flat = placement(mp.Pose(22, 0))
    raised = placement(mp.Pose(22, elevation_deg))

    assert flat.title == (
        "Turn the microphone to +22° (22° RIGHT of the design axis)."
    )
    assert raised.title == (
        "Turn the microphone to +22° (22° RIGHT of the design axis), and "
        f"{abs(elevation_deg)}° {word} mark height — that is 7 in (18 cm) "
        "at the declared 1 m."
    )
    assert raised.body == flat.body


def test_a_behind_prompt_reads_differently_from_the_bearing_at_the_same_azimuth() -> None:
    """Both sit at (0, 0), but they are different places (issue #5330)."""
    bearing = placement(mp.Pose(0, 0))
    behind = placement(mp.Pose(0, 0, kind=mp.POSE_KIND_BEHIND, distance_m=0.1))

    assert behind.text != bearing.text


@pytest.mark.parametrize(
    "program",
    [
        mp.run_preset("speaker", "baseline_express"),
        mp.run_preset("speaker", "baseline_full"),
    ],
    ids=["baseline_express", "baseline_full"],
)
def test_a_program_becomes_its_own_walk_in_table_order(
    program: mp.Preset,
) -> None:
    request = ac.request_for_preset(program)

    assert len(request.stops) == sum(pose.repeats for pose in program.poses)
    assert {(s.pose.azimuth_deg, s.pose.elevation_deg) for s in request.stops} == {
        (p.azimuth_deg, p.elevation_deg) for p in program.poses
    }
    assert len({(s.pose.azimuth_deg, s.pose.elevation_deg) for s in request.stops}) == (
        mp.mic_moves(program.poses)
    )
    assert [stop.regime for stop in request.stops] == [program.regime for pose in program.poses for _ in range(pose.repeats)]
    # A pose's repeats are ADJACENT, so the microphone moves once per distinct pose.
    assert [(s.pose, s.sweeps_per_take) for s in request.stops] == [
        (replace(pose, repeats=1, sweeps_per_take=None), pose.sweeps_per_take or program.sweeps_per_take)
        for pose in program.poses for _ in range(pose.repeats)
    ]
    assert (request.program, request.layout) == (program.preset, program.layout)


def test_a_program_beyond_the_arms_reach_refuses_at_statement_time() -> None:
    with pytest.raises(ac.LateralWalkRefused) as excinfo:
        ac.request_for_preset(
            mp.run_preset("speaker", "baseline_express"), mover=ac.MOVER_ARM,
        )

    assert excinfo.value.reason == refusals.REASON_WALK_OVER_MOVER_ENVELOPE


@pytest.mark.parametrize(
    ("program", "candidates"),
    [
        (mp.preset("tournament/express"), ()),
        (mp.preset("tournament/express"), ("fp-a", "fp-b")),
        (mp.run_preset("tournament", "tournament_full"), ("fp-a", "fp-b", "fp-c")),
        (mp.run_preset("speaker", "baseline_express"), ("fp-a", "fp-b")),
        (mp.run_preset("rear/express", poses=FRONT_AND_BEHIND_POSES), ("base", "fp-a", "muted")),
    ],
    ids=["no-cycle", "one-pose", "three-poses", "with-repeats", "rear-behind"],
)
def test_candidates_expand_pose_major_candidate_minor(
    program: mp.Preset, candidates: tuple[str, ...],
) -> None:
    """A cycle costs captures and never travel."""
    request = ac.request_for_preset(program, candidates=candidates)
    cycle = candidates or ("base",)

    assert {stop.purpose for stop in request.stops} == {program.purpose}
    captures = sum(pose.repeats for pose in program.poses)
    assert len(request.stops) == captures * len(cycle)
    assert [s["candidate_id"] for s in request.to_dict()["stops"]] == list(cycle) * captures
    assert len(request.stops) > 0
    runs = [
        key for key, _ in itertools.groupby(
            s.pose.place for s in request.stops
        )
    ]
    assert len(runs) == len(program.poses)
    assert len(set(runs)) == mp.mic_moves(program.poses)
    assert {stop.regime for stop in request.stops} == {
        ac.REGIME_SUMMED if candidates else ac.REGIME_PER_DRIVER,
    }


def _candidate_batch_plan(request):
    captures = prepare_plan_captures(request, roles_bands=_ROLES_BANDS)
    return place_captures([c.stop.pose for c in captures if c.spec.program_phase == PHASE_LATERAL])


def test_a_plan_past_the_capture_budget_is_refused():
    """128 attempts, and each placement keeps two of them for its retakes."""
    front, side = mp.Pose(0, 0), mp.Pose(20, 0)
    assert len(place_captures([front] * 126)) == 126
    for poses in ([front] * 127, [front] * 63 + [side] * 63):
        with pytest.raises(refusals.CrossoverV2Refused) as refused:
            place_captures(poses)
        assert refused.value.code == refusals.REASON_WALK_OVER_CAPTURE_CAPACITY


def test_three_configs_at_three_poses_use_three_placement_grants():
    request = ac.request_for_preset(
        mp.run_preset("tournament", "tournament_full"), candidates=("base", "fp-a", "fp-b"),
    )
    entries = _candidate_batch_plan(request)
    gate = PositionGate()
    grants = []
    for offset, entry in enumerate(entries):
        index = offset + 1
        if offset % 3 == 0:
            with pytest.raises(CaptureBeginDeferred):
                gate.gate(index, index, entry)
            assert gate.published()["current"] is None
            pending = gate.published()["pending"]
            grants.append((pending["degrees"], pending["vertical_deg"]))
            gate.release(**{name: pending["actions"][0]["body"][name] for name in ("index", "attempt")})
        gate.gate(index, index, entry)
        # A config that the batch admits without a new grant publishes itself too.
        current = gate.published()["current"]
        assert current["index"] == index
        assert current["batch"] == {
            "start": index - offset % 3, "size": 3, "ordinal": offset % 3 + 1,
        }
    assert len(grants) == len(set(grants)) == 3
    gate.abandon_hold()
    assert gate.published()["current"] is None


def test_a_retake_or_recovery_needs_a_new_grant_and_rejects_stale_actions():
    request = ac.request_for_preset(
        mp.run_preset("tournament", "tournament_full"), candidates=("base", "fp-a", "fp-b"),
    )
    first, second, third = _candidate_batch_plan(request)[:3]
    gate = PositionGate()
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(1, 1, first)
    gate.release(1, 1)
    gate.gate(1, 1, first)
    gate.gate(2, 2, second)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(2, 3, second)
    assert gate.published()["pending"]["mover"] == ac.MOVER_HUMAN
    for index, attempt in ((1, 1), (2, 2), (2, None)):
        with pytest.raises(ValueError):
            gate.release(index, attempt)
    assert gate.published()["pending"]["attempt"] == 3
    gate.release(2, 3)
    gate.gate(2, 3, second)
    gate.abandon_hold()
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(2, 3, second)
    gate.release(2, 3)
    gate.abandon_hold()
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(3, 4, third)


@pytest.mark.parametrize(
    "layout", ["seat_cube", "seat_express"],
)
def test_a_categorized_program_walks_summed_whatever_the_candidates_say(layout: str) -> None:
    """The room is measured THROUGH the speaker stage that it sits on."""
    program = mp.run_preset("room", layout)
    request = ac.request_for_preset(program, candidates=())

    assert {stop.regime for stop in request.stops} == {ac.REGIME_SUMMED}
    assert [s.pose for s in request.stops] == list(program.poses)


@pytest.mark.parametrize(
    "stop",
    [
        ac.AngleStop(mp.Pose(0, 0, kind=mp.POSE_KIND_SEAT, seat_offset_m=(0.0, 0.0, 0.0)), ac.REGIME_SUMMED, purpose="room"),
        ac.AngleStop(mp.Pose(0, 0, kind=mp.POSE_KIND_CLOSE, distance_m=0.3), ac.REGIME_SUMMED, purpose="reference"),
    ],
    ids=["seat", "close"],
)
def test_an_arm_reaches_bearings_at_the_mark_and_nothing_else(
    stop: ac.AngleStop,
) -> None:
    """The arm TURNS at the mark, so it reaches no pose stated from anywhere else."""
    with pytest.raises(ac.LateralWalkRefused) as excinfo:
        ac.AngleCaptureRequest(stops=(stop,), mover=ac.MOVER_ARM)

    assert excinfo.value.reason == refusals.REASON_WALK_OVER_MOVER_ENVELOPE
    assert ac.AngleCaptureRequest(stops=(stop,), mover=ac.MOVER_HUMAN).stops == (stop,)


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "nearfield"},
        {"kind": mp.POSE_KIND_SEAT},
        {"seat_offset_m": (0.0, 0.0, 0.0)},
        {"kind": mp.POSE_KIND_SEAT, "seat_offset_m": (0.0, 0.0)},
        {"distance_m": 0},
        {"distance_m": -1},
    ],
    ids=[
        "unknown-kind", "seat-with-no-offset", "bearing-with-an-offset",
        "an-offset-of-two", "no-distance", "a-distance-behind-the-speaker",
    ],
)
def test_a_pose_refuses_a_kind_it_cannot_state(fields: dict) -> None:
    with pytest.raises(ValueError):
        mp.Pose(0, 0, **fields)


def test_a_seat_stop_is_stated_from_the_head_not_the_mark() -> None:
    program = mp.run_preset("room", "seat_cube")
    texts = [placement(stop.pose).text for stop in ac.request_for_preset(program).stops]
    assert len(texts) == len(set(texts)) == 7


@pytest.mark.parametrize("elevation", [0, 10])
def test_position_gate_names_the_behind_pose_without_changing_the_action_body(elevation):
    request = ac.request_for_preset(mp.run_preset("rear/pair", poses=FRONT_AND_BEHIND_POSES), candidates=("rear-candidate",))
    front, behind = request.stops
    gate = PositionGate()
    actions = [gate.invitation(placement(replace(stop.pose, elevation_deg=elevation)))["actions"][0]
               for stop in (front, behind)]
    assert [action["id"] for action in actions] == ["position_ready", "position_ready"]
    assert actions[0]["label"] != actions[1]["label"]
    assert actions[0]["body"] == actions[1]["body"] == {
        "index": 1, "attempt": 1, "degrees": 0, "vertical_deg": elevation,
    }
    if elevation:
        assert all(action["label"].endswith(elevation_clause(elevation)) for action in actions)


#: Literal on purpose, not derived: a person acts on these sentences.
_ON_AXIS = (
    "Leave the microphone on the design axis (0°). "
    "On the mark, 1 m out, pointed at the speaker."
)
_LEFT_20 = (
    "Turn the microphone to -20° (20° LEFT of the design axis). "
    "Keep it 1 m from the speaker and pointed at it."
)
_RIGHT = (
    "Turn the microphone to +{deg}° ({deg}° RIGHT of the design axis). "
    "Keep it 1 m from the speaker and pointed at it."
)
_RAISED = (
    "Keep the microphone on the design axis (0°), and 10° {word} mark "
    "height — that is 7 in (18 cm) at the declared 1 m. "
    "On the mark, 1 m out, pointed at the speaker."
)

#: ``(angle_deg, elevation_deg, prompt text)`` per stop, in walk order.
_GOLDEN_BASELINE_EXPRESS = (
    (0, 0, _ON_AXIS),
    (0, 0, _ON_AXIS),
    (-20, 0, _LEFT_20),
    (20, 0, _RIGHT.format(deg=20)),
    (30, 0, _RIGHT.format(deg=30)),
    (0, -10, _RAISED.format(word="BELOW")),
    (0, 10, _RAISED.format(word="ABOVE")),
)


@pytest.mark.parametrize(
    ("candidates", "regime", "price"),
    [
        ((), ac.REGIME_PER_DRIVER, (6, 9)),
        (("base", "fpA"), ac.REGIME_SUMMED, (6, 15)),
    ],
    ids=["no-cycle", "two-candidates"],
)
def test_shipped_program_geometry_and_full_capture_price(
    candidates: tuple[str, ...], regime: str, price: tuple[int, int],
) -> None:
    request = ac.request_for_preset(
        mp.run_preset("speaker", "baseline_express"), candidates=candidates,
    )
    captures = prepare_plan_captures(request)
    assert [
        (capture.spec.position_deg, capture.spec.vertical_deg, capture.stop.regime, capture.spec.prompt)
        for capture in captures[-len(request.stops):]
    ] == [
        (angle, elevation, regime, text)
        for angle, elevation, text in _GOLDEN_BASELINE_EXPRESS
        for _candidate in (candidates or ("",))
    ]
    assert (mp.mic_moves(capture.stop.pose for capture in captures), len(captures)) == price


def test_the_seat_cube_banks_as_seven_distinct_ungated_seat_takes(
    tmp_path: Path,
) -> None:
    bundle, = (bank_seat_round(tmp_path) / "bundle").iterdir()
    rows = bundle_measurements(bundle, phase=PHASE_LATERAL)
    takes = [
        json.loads(take_artifact_path(bundle, row.path).read_text(encoding="utf-8"))
        for row in rows
    ]

    assert len(takes) == 7
    assert {take["pose_kind"] for take in takes} == {mp.POSE_KIND_SEAT}
    assert {take["gating_applied"] for take in takes} == {False}
    assert {take["mark_distance_m"] for take in takes} == {None}
    assert {curve["role"] for take in takes for curve in take["curves"]} == {"summed"}
    assert len({doc_pose_key(take) for take in takes}) == 7


@pytest.mark.parametrize("layout", ["seat_cloud", "room_quick"])
def test_room_candidate_batch_needs_a_new_start_at_each_physical_position(layout):
    program = mp.run_preset("room", layout)
    request = ac.request_for_preset(program, mover=program.mover or ac.MOVER_HUMAN, candidates=("base", "room-fp"))
    entries = _candidate_batch_plan(request)
    assert len(entries) == sum(pose.repeats for pose in program.poses) * 2
    for offset, entry in enumerate(entries):
        assert (entry.batch_start, entry.batch_size, entry.ordinal) == (offset - offset % 2 + 1, 2, offset % 2 + 1)
        assert f"{entry.ordinal} of 2" in entry.prompt["progress"]
    assert len({entry.batch_start for entry in entries}) == mp.mic_moves(program.poses)


def test_each_summed_stop_gets_a_spec_at_its_own_pose_and_a_per_driver_stop_none() -> None:
    """A per-driver stop plays the phase's own program."""
    request = ac.AngleCaptureRequest(
        stops=(
            ac.AngleStop(mp.Pose(0, 0), ac.REGIME_PER_DRIVER, purpose="speaker"),
            ac.AngleStop(mp.Pose(20, 5), ac.REGIME_SUMMED, "fp-a", purpose="speaker"),
        ),
        candidates=("base", "fp-a"),
    )

    assert ac.stop_specs(request, baseline_id="banked-base") == (
        None,
        MeasureSpec(kind=MEASURE_KIND_CANDIDATE, position_deg=20, vertical_deg=5,
                    prompt=placement(request.stops[1].pose).text, candidate_id="fp-a", graph_scope="candidate"),
    )


@pytest.mark.parametrize("repeats", [1, 3])
@pytest.mark.parametrize("candidates", [(), ("base",), ("base", "room-fp"), ("base", "room-fp", "base")])
def test_request_document_and_capture_schedule(repeats, candidates):
    row = mp.run_preset("room", "room_quick")
    request = ac.request_for_preset(
        replace(row, poses=tuple(replace(pose, repeats=repeats) for pose in row.poses)), mover=ac.MOVER_ARM,
        candidates=candidates, level=ac.LevelPolicy(level_db=-25),
    )
    doc = request.to_dict()
    assert doc["candidates"] == list(candidates)
    assert [stop["candidate_id"] for stop in doc["stops"]] == list(candidates or ("base",)) * 3 * repeats
    assert doc["level"] == {"level_db": -25}
    assert doc["level_source"] == "operator"
    specs = ac.stop_specs(request, baseline_id="banked-base")
    assert {spec.kind for spec in specs if spec.candidate_id == "banked-base"} == {MEASURE_KIND_VERIFY}
    assert all(spec.kind == MEASURE_KIND_CANDIDATE for spec in specs if spec.candidate_id == "room-fp")
    assert len(specs) == 3 * max(1, len(candidates)) * repeats
    assert [spec.position_deg for spec in specs] == [
        angle for angle in (0, -20, 20) for _ in range(max(1, len(candidates)) * repeats)
    ]
    captures = prepare_plan_captures(request)
    assert (len(captures), mp.mic_moves(capture.stop.pose for capture in captures)) == (len(specs), 3)


@pytest.mark.parametrize("row, pair", [("branches", ("woofer", "tweeter")),
                                       ("front_rear", ("woofer", "woofer:rear"))])
def test_a_branch_row_names_its_pair_onto_the_spec(row, pair):
    """The registry row, not the box's acoustic roles, decides the pair."""
    request = ac.request_for_preset(mp.preset(row), candidates=("trial",))
    assert {stop.branch_pair for stop in request.stops} == {mp.preset(row).branch_pair}
    specs = ac.stop_specs(request, baseline_id="banked-base", roles_bands=_ROLES_BANDS)
    assert {spec.branch_target_ids for spec in specs} == {pair}


def test_only_a_branches_stop_may_name_a_branch_pair():
    with pytest.raises(vocabulary.CrossoverV2FlowError):
        ac.AngleStop(mp.Pose(0, 0), ac.REGIME_SUMMED, branch_pair=mp.BRANCH_PAIR_FRONT_REAR, purpose="speaker")


@pytest.mark.parametrize("preset, candidates, parent", [
    ("rear/pair", (), "applied"), ("rear/pair", ("base",), "applied"), ("rear/pair", ("fp-a",), "fp-a"),
    ("rear/pair", ("fp-a", "fp-b"), None),
    ("branches/express", (), None), ("branches/express", ("base",), None), ("branches/express", ("fp-a",), "fp-a"),
])
def test_a_rear_pair_plays_its_parent_with_the_rear_stage_cleared(preset, candidates, parent):
    """ADR-0386 picks the parent. ADR-0436 clears the rear stage, bass and room."""
    row = mp.run_preset(preset)
    if parent is None:
        with pytest.raises(ac.LateralWalkRefused) as refused:
            ac.request_for_preset(row, candidates=candidates)
        assert refused.value.reason == refusals.REASON_MEASUREMENT_CANDIDATE_REQUIRED
        return
    request = ac.request_for_preset(row, candidates=candidates)
    specs = ac.stop_specs(request, baseline_id="applied", roles_bands=_ROLES_BANDS)
    cleared = ("room_correction", "bass_extension", "rear_calibration") if row.purpose == mp.PURPOSE_REAR else ()
    assert {(spec.graph_scope, spec.candidate_id, spec.cleared_layers) for spec in specs} == {
        ("candidate_branches", parent, cleared)}


@pytest.mark.parametrize("level_db", [math.nan, math.inf, -math.inf, True, "-20", 1, -60, -1000])
def test_invalid_level_policy_refuses_at_construction(level_db):
    with pytest.raises(ac.LateralWalkRefused) as refused:
        ac.LevelPolicy(level_db=level_db)
    assert refused.value.reason == refusals.REASON_WALK_LEVEL_POLICY_INVALID


@pytest.mark.parametrize("program,layout,mover,reason", [
    ("room", "room_quick", ac.MOVER_ARM, None),
    ("room", "room_quick", ac.MOVER_HUMAN, refusals.REASON_WALK_MOVER_MISMATCH),
    ("room", "seat_cloud", ac.MOVER_HUMAN, None),
    ("room", "seat_cloud", ac.MOVER_ARM, refusals.REASON_WALK_OVER_MOVER_ENVELOPE),
])
def test_program_mover_constraints_refuse_by_name(program, layout, mover, reason):
    row = mp.run_preset(program, layout)
    if reason is None:
        assert ac.request_for_preset(row, mover=mover).mover == mover
    else:
        with pytest.raises(ac.LateralWalkRefused) as refused:
            ac.request_for_preset(row, mover=mover)
        assert refused.value.reason == reason


def test_stop_specs_places_the_banked_baseline_without_opening_it(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("pure planning opened the candidate bank")
    monkeypatch.setattr("jasper.active_speaker.tune.base.baseline_candidate_id", unexpected)
    request = _stops_at([0, 20], regimes=(ac.REGIME_SUMMED,))
    specs = ac.stop_specs(request, baseline_id="banked-base")
    assert [spec.candidate_id for spec in specs] == ["banked-base", "banked-base"]
    assert {spec.graph_scope for spec in specs} == {"candidate"}


def test_a_stop_is_one_take_of_its_pose():
    """A pose's repeats are its duplicate stops (#5737 F1)."""
    row = mp.run_preset("speaker", "baseline_express")
    doc = ac.request_for_preset(row).to_dict()
    assert [stop["pose"] for stop in doc["stops"]].count({"azimuth_deg": 0, "elevation_deg": 0}) == row.poses[0].repeats > 1
    assert not any("repeats" in stop["pose"] for stop in doc["stops"])
    with pytest.raises(vocabulary.CrossoverV2FlowError):
        ac.AngleStop(mp.Pose(0, 0, repeats=3), ac.REGIME_PER_DRIVER, purpose="speaker")


_NEAR_FIELD, _CEILING = mp.preset("nearfield/each").stimulus, {"ceiling_hz": 1100.0}


@pytest.mark.parametrize("regime,driver,stimulus", [
    (mp.REGIME_SUMMED, "woofer", _CEILING), (mp.REGIME_SUMMED, "", _NEAR_FIELD),
    (mp.REGIME_SUMMED, "woofer", {**_NEAR_FIELD, "gap_s": 3.0}),
    (mp.REGIME_PER_DRIVER, "", _CEILING)],
    ids=["ceiling-on-one-driver", "band-on-the-candidate-graph", "gap-past-the-standby-bound", "ceiling-on-each-driver"])
def test_a_stop_whose_stimulus_cannot_play_refuses_by_name(regime, driver, stimulus):
    """See ADR-0431 and #5737: the analysis and the amplifier both bound the silences."""
    with pytest.raises(ac.LateralWalkRefused) as refused:
        ac.AngleStop(mp.Pose(0, 0, driver=driver), regime, purpose="speaker", stimulus=stimulus)
    assert refused.value.reason == refusals.REASON_WALK_STIMULUS_NOT_ACCEPTED
