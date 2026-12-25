# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Reset the measurement journey while preserving the speaker setup."""

from __future__ import annotations

from jasper.web import correction_crossover_v2_state as v2state

import pytest

from jasper.web import correction_crossover_flow as flow


def _reset_scaffold(monkeypatch):
    monkeypatch.setattr(flow, "handle_status", lambda *, capture=None: ({}, 200))
    monkeypatch.setattr(
        "jasper.web.correction_crossover_flow._build_envelope_logged",
        lambda status: {"screen": "start", "active": True, "steps": [], "nudges": []},
    )


def test_handle_reset_clears_stale_v2_state_under_v2_flow(monkeypatch, tmp_path):
    """W6.10 fold-in: Start-over must clear the durable v2 conductor state so the
    next envelope serves the clean start screen."""

    v2state.set_state_path_for_tests(tmp_path / "v2_state.json")
    try:
        v2state.save_v2_state({
            "session_id": "cap_x",
            "candidate": {"fingerprint": "fp"},
            "failure": {"code": "position_hold_expired"},
        })
        assert v2state.load_v2_state() is not None
        _reset_scaffold(monkeypatch)

        payload, status = flow.handle_reset()

        assert status == 200
        assert payload["screen"] == "start"
        # The durable v2 state is gone — a fresh journey starts at the
        # microphone check, not the stale failure screen.
        assert v2state.load_v2_state() is None
    finally:
        v2state.set_state_path_for_tests(None)


@pytest.mark.parametrize("terminal", ["complete", "stopped", "failed"])
def test_reset_clears_the_terminal_capture_from_the_page(monkeypatch, terminal):
    from jasper.active_speaker.crossover_envelope_v2 import build_crossover_envelope_v2
    from jasper.web import correction_capture, correction_handlers

    _reset_scaffold(monkeypatch)
    monkeypatch.setattr(v2state, "reset_v2_journey_state", lambda: None)
    monkeypatch.setattr(correction_capture, "_pending_capture", None)
    monkeypatch.setattr(correction_capture, "_capture_slot", {
        "kind": "crossover_v2:session", "status": terminal,
    })
    monkeypatch.setattr(flow, "_build_envelope_logged", build_crossover_envelope_v2)
    monkeypatch.setattr(flow, "handle_status", lambda *, capture=None: ({
        "active": True, "setup": {"active": True, "status": "ready"}, "capture": capture,
    }, 200))
    envelope, status = correction_handlers._handle_crossover_reset()
    assert status == 200
    assert envelope["screen"] == "awaiting_plan"
    assert correction_capture._get_capture_slot_for("crossover_v2:") is None
