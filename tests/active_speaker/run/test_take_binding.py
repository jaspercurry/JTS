# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from jasper.active_speaker.plan.spec import MeasureSpec
from jasper.active_speaker.refusals import TakeVerdict
from jasper.active_speaker.run import take_binding
from tests.measurement_session_fixtures import FakeSeams, _conductor, _phase_program

PLAN = {1: "check", 2: "timing", 3: "measure", 4: "lateral", 5: "verify"}


def test_each_take_is_graded_by_the_phase_its_own_plan_row_gives_it(monkeypatch):
    """A take's program can name another phase than its plan does: a timing take plays VERIFY's sweep, and a
    lateral take of one driver plays MEASURE's."""
    conductor = _conductor(FakeSeams(), index_phase_map=PLAN, gain_plan_db={"woofer": -30.0, "tweeter": -30.0})
    records, manifest = SimpleNamespace(), SimpleNamespace(calibration={}, capture_record=dict)
    named = {phase: {"calibration_id": phase} for phase in PLAN.values()}
    takes = take_binding.TakeBinding(conductor, records, manifest, {
        "calibration": named, "capture_provenance": {phase: {"capture_calibration": named[phase]} for phase in named}})
    assess = Mock(return_value=TakeVerdict(True, evidence={"next_gain_db.woofer": -40.0}))
    monkeypatch.setattr(take_binding, "assess", assess)

    banked = {}
    for index, phase in PLAN.items():
        banked[phase] = {"take_id": phase, "index": 9, "capture_index": index, "program": _phase_program(conductor, phase).to_dict(),
                         "graph_scope": "timing", "graph_fingerprint": "played", "position_deg": 0, "vertical_deg": 0}
        assert records.enrich(None, banked[phase])["capture_calibration"] == named[phase]
        assert manifest.calibration["id"] == phase

    levels = {"level_verdict": TakeVerdict(True), "level_asked_dbfs": -20.0, "pose_level": object()}
    gains, anchors = {}, {}
    for phase in ("lateral", "verify", "measure", "timing", "check"):
        takes.grade(banked[phase], **levels)
        records.after_bank(banked[phase], "")
        gains[phase] = conductor.compose_program(MeasureSpec(kind="baseline"), None).segment("sweep_w").gain_db
        anchors[phase] = conductor.timing_prior

    asked = [call.kwargs for call in assess.call_args_list]
    assert [(inputs["phase"], "caps_dbfs" in inputs, inputs["prior_verdict"] is not None) for inputs in asked] == [
        ("measure", True, False), ("verify", False, False), ("measure", True, False), ("verify", False, False),
        ("check", False, True)]
    assert all(inputs["gain_ceiling_db"] is conductor.measure_gain_ceiling_db for inputs in asked)
    assert all(levels.items() <= inputs.items() for inputs in asked)
    assert (gains["lateral"], gains["measure"]) == (-30.0, -40.0)
    assert anchors == {"lateral": None, "verify": None, "measure": None, "timing": "timing", "check": "timing"}
