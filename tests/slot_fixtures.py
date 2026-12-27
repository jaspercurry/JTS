# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0
"""Runs that a test puts in the measurement slot."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import pytest

from jasper.active_speaker.plan.programs import Pose
from jasper.active_speaker.run.host import PreparedRun
from jasper.active_speaker.run.position_gate import PositionGate
from jasper.active_speaker.run.runner import RunSignals
from jasper.active_speaker.run.walk import place_captures
from jasper.platform.systemd import no_hold
from jasper.web import correction_crossover_flow, correction_handlers, correction_setup
from jasper.web.measurement_slot import RunSlot


@pytest.fixture
def slot(monkeypatch):
    fresh = RunSlot()
    for module in (correction_crossover_flow, correction_handlers, correction_setup):
        monkeypatch.setattr(module, "SLOT", fresh)
    return fresh


async def _nothing() -> None:
    return None


def prepared_run(walk: Callable[[], Awaitable[None]] = _nothing, *, session_id: str = "run-1",
                 opened: Callable[[], Any] = lambda: None, gate: PositionGate | None = None) -> PreparedRun:
    def open_run():
        opened()
        return walk

    return PreparedRun(session_id=session_id, open=open_run, signals=RunSignals(), staged={},
                       position_gate=gate or PositionGate(), first=place_captures([Pose(0, 0), Pose(30, 0)])[0])


def start(slot: RunSlot, run: PreparedRun, idle_hold: Any = no_hold) -> dict[str, Any]:
    slot.stage(run)
    return slot.place(1, 1, run.session_id, idle_hold=idle_hold)


def post(path: str, body: dict[str, Any] | None = None, *, idle_hold: Any = no_hold) -> tuple[dict[str, Any], int]:
    """One POST body behind the daemon's own guard: the payload and the status it answers."""
    raw, answers = json.dumps(body or {}).encode(), []

    def send(payload, status=200):
        answers.append((payload, int(status)))

    handler = SimpleNamespace(
        path=path, idle_hold=idle_hold, headers={"Content-Length": str(len(raw))}, rfile=io.BytesIO(raw), _send_json=send,
        _send_client_error=lambda exc, status=400: send(correction_setup.refusal_envelope(exc), status))
    correction_setup._run_post_route(handler, correction_setup._POST_ROUTES[path], path)
    (answer,) = answers
    return answer
