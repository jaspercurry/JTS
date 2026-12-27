# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Start over: forget the run and keep the speaker setup."""

from __future__ import annotations

import pytest

from jasper.active_speaker.run import state as run_state
from jasper.web import measurement_page
from tests.slot_fixtures import post, slot as slot


@pytest.mark.parametrize("record", [
    None, {"kind": "crossover_v2:session", "status": "complete"}, {"kind": "crossover_v2:session", "status": "stopped"},
    {"kind": "crossover_v2:session", "status": "failed"},
])
def test_start_over_forgets_the_run_and_its_ended_capture(monkeypatch, tmp_path, slot, record):
    monkeypatch.setattr(run_state, "STATE_PATH", tmp_path / "v2_state.json")
    monkeypatch.setattr(slot, "_record", record)
    monkeypatch.setattr(measurement_page, "speaker_status", lambda: {
        "active": True, "setup": {"active": True, "status": "ready"},
        "crossover_v2": {"failure": (run_state.load() or {}).get("failure"), "needs_recovery": False}})
    run_state.save({"session_id": "cap_x", "failure": {"code": "position_hold_expired"}})

    envelope, status = post("/crossover/reset")

    assert (status, envelope["screen"]) == (200, "awaiting_plan")
    assert run_state.load() is None
    assert slot.snapshot() is None
