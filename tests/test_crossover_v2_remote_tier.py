# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import io
import json
import logging
import re
import secrets
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from jasper.active_speaker import angle_capture as ac
from jasper.active_speaker.measurement_programs import Pose
from jasper.active_speaker.crossover_v2 import capture_plan
from jasper.active_speaker.crossover_v2.refusal_copy import (
    CrossoverV2Refused,
    REASON_REGISTRY,
)
from jasper.active_speaker.crossover_v2.capture_plan import (
    AUTO_ADVANCE_COUNTDOWN,
    AUTO_ADVANCE_TAP,
    POSITION_DEG_KEY,
    POSITION_ROLE_KEY,
    position_angle_deg,
)
from jasper.active_speaker.crossover_v2.spatial import (
    POSITION_ROLE_OFFAX,
    POSITION_ROLE_ONAX,
)
from jasper.active_speaker.crossover_v2.contracts import CrossoverV2FlowError
from jasper.active_speaker.crossover_v2.capture_source import (
    CaptureBeginDeferred,
    CaptureBeginRefused,
)
from jasper.web._common import CSRF_COOKIE_NAME
from jasper.active_speaker.crossover_v2.position_gate import (
    POSITION_HOLD_CODE,
    POSITION_HOLD_EXPIRED_CODE,
    POSITION_READY_ENDPOINT,
    RETAKE_ENDPOINT,
    COMPLETE_ENDPOINT,
    POSITION_TARGET_MISSING_CODE,
    REMOTE_POSITION_HOLD_BUDGET_S,
    SESSION_CEILING_EXPIRED_CODE,
    PositionGate,
)

from tests._log_events import event_fields, event_records

# The autouse fixtures come by name: an unused import needs the redundant alias.
from tests.crossover_v2_fixtures import (
    _isolated_v2_state as _isolated_v2_state,
    _production_host_seams as _production_host_seams,
)
from jasper.web import correction_capture, correction_handlers


pytestmark = pytest.mark.usefixtures("a_process_with_a_volume_owner")

def _entry(degrees, role=POSITION_ROLE_ONAX):
    return SimpleNamespace(
        screen={POSITION_DEG_KEY: str(degrees), POSITION_ROLE_KEY: role}
    )


def test_an_unsigned_lateral_pose_is_refused():
    unsigned = capture_plan.CloudPositionPrompt(
        headline="Same measurement, wider spot.",
        offset_cm=75.0,
        role=POSITION_ROLE_OFFAX,
        pose=Pose(0, 0),
    )
    assert unsigned.lateral_sign == 0
    with pytest.raises(CrossoverV2FlowError, match="declares no side"):
        position_angle_deg(unsigned)
    # An at-mark pose has no sign either: it is truly 0 degrees.
    assert position_angle_deg(capture_plan.CloudPositionPrompt("Stay on the mark.", pose=Pose(0, 0))) == 0


def test_the_gate_defers_until_the_driver_releases_and_then_admits():
    gate = PositionGate()
    entry = _entry(-7, POSITION_ROLE_ONAX)
    with pytest.raises(CaptureBeginDeferred) as held:
        gate.gate(3, 3, entry)
    assert held.value.code == POSITION_HOLD_CODE
    pending = gate.published()["pending"]
    assert pending["index"] == 3
    assert pending["attempt"] == 3
    assert pending["degrees"] == -7
    assert pending["role"] == POSITION_ROLE_ONAX
    assert pending["actions"][0]["endpoint"] == POSITION_READY_ENDPOINT
    assert pending["actions"][0]["body"] == {
        "index": 3, "attempt": 3, "degrees": -7, "vertical_deg": 0,
    }
    # The run loop asks for the same begin again for the whole hold.
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(3, 3, entry)
    gate.release(3, 3)
    assert gate.published()["pending"] is None
    gate.gate(3, 3, entry)  # no raise
    gate.gate(3, 3, entry)


def test_the_gate_holds_each_attempt_separately():
    """The arm must be confirmed for the capture that is about to run."""
    gate = PositionGate()
    entry = _entry(22, POSITION_ROLE_OFFAX)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(5, 5, entry)
    gate.release(5, 5)
    gate.gate(5, 5, entry)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(5, 6, entry)


@pytest.mark.parametrize("stale", [False, True])
def test_an_unmatched_release_is_refused_without_admitting_a_future_pose(stale):
    gate = PositionGate()
    if stale:
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(3, 3, _entry(-7))
        gate.release(3, 3)
        gate.gate(3, 3, _entry(-7))
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))
    with pytest.raises(CrossoverV2Refused) as refused:
        gate.release(3, 3)
    assert refused.value.code == "capture_slot_busy"
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(4, 4, _entry(7))
    assert gate.published()["pending"]["index"] == 4


def test_a_hold_whose_driver_never_answers_expires_loudly():
    """The run loop asks again forever, so a dead driver would hold the volume and the paused voice."""
    now = {"t": 0.0}
    gate = PositionGate(clock=lambda: now["t"])
    entry = _entry(-22, POSITION_ROLE_OFFAX)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(2, 2, entry)
    now["t"] = REMOTE_POSITION_HOLD_BUDGET_S  # at the budget: still held
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(2, 2, entry)
    now["t"] = REMOTE_POSITION_HOLD_BUDGET_S + 1.0
    with pytest.raises(CaptureBeginRefused) as refused:
        gate.gate(2, 2, entry)
    assert refused.value.code == POSITION_HOLD_EXPIRED_CODE
    assert gate.published()["pending"] is None


def test_a_walk_that_outlives_its_ceiling_is_named_rather_than_left_generic():
    """The cumulative bound (#2506)."""
    now = {"t": 0.0}
    gate = PositionGate(clock=lambda: now["t"])
    entry = _entry(-7, POSITION_ROLE_ONAX)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(9, 9, entry)
    # A slow driver, far below its own hold budget.
    now["t"] = 280.0
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(9, 9, entry)
    assert now["t"] < REMOTE_POSITION_HOLD_BUDGET_S
    gate.note_session_ceiling_expired()
    with pytest.raises(CaptureBeginRefused) as refused:
        gate.gate(9, 9, entry)
    assert refused.value.code == SESSION_CEILING_EXPIRED_CODE
    assert refused.value.code != POSITION_HOLD_EXPIRED_CODE
    assert gate.published()["pending"] is None


def test_the_modal_ceiling_death_announces_no_hold_it_is_about_to_refuse(caplog):
    logger_name = "jasper.active_speaker.crossover_v2.position_gate"
    # The control: ``position_pending`` is an INFO line, so prove that this capture sees it.
    healthy = PositionGate()
    with caplog.at_level(logging.INFO, logger=logger_name):
        with pytest.raises(CaptureBeginDeferred):
            healthy.gate(4, 4, _entry(7))
    assert event_records(caplog, "correction.crossover_v2_position_pending")

    caplog.clear()
    gate = PositionGate()
    with caplog.at_level(logging.INFO, logger=logger_name):
        gate.note_session_ceiling_expired()
        with pytest.raises(CaptureBeginRefused) as refused:
            gate.gate(4, 4, _entry(7))  # a hold that this gate never opened
    assert refused.value.code == SESSION_CEILING_EXPIRED_CODE
    assert not event_records(caplog, "correction.crossover_v2_position_pending")
    ceiling = event_fields(caplog, "correction.crossover_v2_session_ceiling_expired")
    assert ceiling["waited_s"] == "0.0"
    assert gate.published()["pending"] is None


def test_a_stalled_driver_keeps_its_own_name_when_both_bounds_are_past():
    now = {"t": 0.0}
    gate = PositionGate(clock=lambda: now["t"])
    entry = _entry(22, POSITION_ROLE_OFFAX)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(6, 6, entry)
    gate.note_session_ceiling_expired()
    now["t"] = REMOTE_POSITION_HOLD_BUDGET_S + 1.0
    with pytest.raises(CaptureBeginRefused) as refused:
        gate.gate(6, 6, entry)
    assert refused.value.code == POSITION_HOLD_EXPIRED_CODE


def test_the_ceiling_latch_leaves_an_already_released_begin_alone():
    gate = PositionGate()
    entry = _entry(0)
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(3, 3, entry)
    gate.release(3, 3)
    gate.note_session_ceiling_expired()
    gate.gate(3, 3, entry)  # no raise


def _label_at(degrees):
    gate = PositionGate()
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(1, 1, _entry(degrees))
    return gate.published()["pending"]["actions"][0]["label"]


def test_the_release_label_signs_a_bearing_but_never_signs_zero():
    assert "0" in _label_at(0)
    assert "+0" not in _label_at(0)
    assert _label_at(7) != _label_at(-7)
    assert "+7" in _label_at(7)


@pytest.mark.parametrize("mover", ac.MOVERS)
@pytest.mark.parametrize("policy", [AUTO_ADVANCE_TAP, AUTO_ADVANCE_COUNTDOWN, ""])
def test_pending_and_join_actions_belong_to_the_mover(mover, policy):
    gate = PositionGate(mover=mover)
    entry = SimpleNamespace(screen={POSITION_DEG_KEY: "0", "auto_advance": policy})
    invitation = gate.invitation(entry)
    assert gate.published()["pending"] is None
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(1, 1, entry)
    pending = gate.published()["pending"]
    assert invitation == {**pending, "actions": pending["actions"][:1]}
    assert pending["mover"] == mover
    assert [(a["id"], a["endpoint"], a["body"]) for a in pending["actions"]] == ([
        ("position_ready", POSITION_READY_ENDPOINT,
         {"index": 1, "attempt": 1, "degrees": 0, "vertical_deg": 0}),
        ("retake", RETAKE_ENDPOINT, {}),
        ("done", COMPLETE_ENDPOINT, {}),
    ] if mover == ac.MOVER_HUMAN else [])


def test_the_ceiling_refusal_is_a_registry_code_with_its_own_sentence():
    assert SESSION_CEILING_EXPIRED_CODE in REASON_REGISTRY
    spec = REASON_REGISTRY[SESSION_CEILING_EXPIRED_CODE]
    assert spec.retry_budget == 0
    assert spec.message != REASON_REGISTRY[POSITION_HOLD_EXPIRED_CODE].message


#: Words that name one of the two movers. A person and an arm reach the same refusals, so a
#: sentence that names either one is false for the other (#2879).
_MOVER_WORDS = ("positioner", "positioners", "driver", "drivers", "arm", "arms")


def test_the_gates_three_refusals_name_neither_mover():
    pattern = re.compile(r"\b(" + "|".join(_MOVER_WORDS) + r")\b", re.IGNORECASE)
    for code in (POSITION_HOLD_EXPIRED_CODE, POSITION_TARGET_MISSING_CODE, SESSION_CEILING_EXPIRED_CODE):
        spec = REASON_REGISTRY[code]
        found = pattern.findall(spec.message)
        assert not found, f"{code} names a mover: {found} in {spec.message!r}"
        assert "microphone" in spec.message


def test_an_entry_with_no_target_is_refused_not_measured():
    """A remote plan gives every entry a target."""
    gate = PositionGate()
    with pytest.raises(CaptureBeginRefused) as refused:
        gate.gate(1, 1, SimpleNamespace(screen={}))
    assert refused.value.code == POSITION_TARGET_MISSING_CODE
    assert gate.published()["pending"] is None


def _json_handler(payload: str):
    body = payload.encode()
    return SimpleNamespace(
        headers={"Content-Length": str(len(body))}, rfile=io.BytesIO(body),
    )


@contextmanager
def _live_remote_slot(gate):
    from jasper.web import correction_capture

    correction_capture._set_capture_slot(None)
    assert correction_capture._begin_capture_slot(
        "crossover_v2:session", position_gate=gate,
    )
    try:
        yield
    finally:
        correction_capture._set_capture_slot(None)


def test_a_live_hold_reaches_the_envelope_on_the_capture_block():
    gate = PositionGate()
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(2, 2, _entry(-22, POSITION_ROLE_OFFAX))
        capture = correction_capture._get_capture_slot_for("crossover_v2:")
        pending = capture["position_pending"]
        assert pending["degrees"] == -22
        assert pending["index"] == 2
        assert pending["actions"][0]["endpoint"] == POSITION_READY_ENDPOINT
        assert correction_capture._get_capture_slot_for("sync:") is None
        # Nothing records while the gate waits.
        assert "position_current" not in capture
        gate.release(2, 2)
        capture = correction_capture._get_capture_slot_for("crossover_v2:")
        assert "position_pending" not in capture
        assert "position_current" not in capture
        gate.gate(2, 2, _entry(-22, POSITION_ROLE_OFFAX))
        current = correction_capture._get_capture_slot_for("crossover_v2:")["position_current"]
        assert (current["index"], current["attempt"]) == (2, 2)
        assert current["batch"] == {"start": 2, "size": 1, "ordinal": 1}


def test_a_finished_session_stops_advertising_its_hold():
    """The hold rides the capture slot, so the terminal transition must drop it."""
    gate = PositionGate()
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(1, 1, _entry(0))
        assert correction_capture._get_capture_slot_for("crossover_v2:")["position_pending"]
        # The same for a session that ends in the middle of an entry.
        gate.release(1, 1)
        gate.gate(1, 1, _entry(0))
        assert correction_capture._get_capture_slot_for("crossover_v2:")["position_current"]
        correction_capture._set_capture_slot(
            {"status": "complete", "kind": "crossover_v2:session"}
        )
        assert correction_capture._capture_position_gate is None
        capture = correction_capture._get_capture_slot_for("crossover_v2:")
        assert "position_pending" not in capture
        assert "position_current" not in capture
        with pytest.raises(CrossoverV2Refused) as refused:
            correction_handlers._handle_crossover_v2_position_ready(_json_handler('{"index": 1, "attempt": 1}'))
        assert refused.value.code == "capture_slot_busy"


def test_the_ceiling_detector_reaches_the_live_gate_and_only_when_it_fires():
    """The wiring behind the cumulative bound (#2506)."""
    gate = PositionGate()
    quiet = SimpleNamespace(enforce_session_volume_ceiling_if_stale=lambda *_: False)
    stale = SimpleNamespace(enforce_session_volume_ceiling_if_stale=lambda *_: True)
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(7, 7, _entry(-22, POSITION_ROLE_OFFAX))
        correction_capture._enforce_session_volume_ceiling(quiet)
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(7, 7, _entry(-22, POSITION_ROLE_OFFAX))
        correction_capture._enforce_session_volume_ceiling(stale)
        with pytest.raises(CaptureBeginRefused) as refused:
            gate.gate(7, 7, _entry(-22, POSITION_ROLE_OFFAX))
        assert refused.value.code == SESSION_CEILING_EXPIRED_CODE
    # A tap-paced session has no gate; the poll must not raise on that.
    correction_capture._enforce_session_volume_ceiling(stale)


def test_an_abandoned_hold_stops_being_the_advertised_position():
    gate = PositionGate()
    with pytest.raises(CaptureBeginDeferred):
        gate.gate(2, 2, _entry(22, POSITION_ROLE_OFFAX))
    assert gate.published()["pending"]["index"] == 2

    gate.abandon_hold()
    assert gate.published()["pending"] is None
    gate.abandon_hold()  # idempotent, and safe with nothing open

    with pytest.raises(CaptureBeginDeferred):
        gate.gate(1, 3, _entry(0))
    pending = gate.published()["pending"]
    assert (pending["index"], pending["attempt"], pending["degrees"]) == (1, 3, 0)
    gate.release(1, 3)
    gate.gate(1, 3, _entry(0))


def test_the_release_route_admits_the_pending_capture():
    gate = PositionGate()
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))
        body = correction_handlers._handle_crossover_v2_position_ready(_json_handler('{"index": 4, "attempt": 4}'))
        assert body["ok"] is True
        assert body["released"]["degrees"] == 7
        gate.gate(4, 4, _entry(7))  # no raise


@contextmanager
def _serving():
    from jasper.web import (
        correction_setup,
    )

    server = correction_setup.make_server(("127.0.0.1", 0), hostname="jts.local")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = secrets.token_urlsafe(32)

    def post(path: str, body: bytes) -> tuple[int, bytes]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=body,
            method="POST",
            headers={
                "Host": "jts.local",
                "Content-Type": "application/json",
                "X-CSRF-Token": token,
                "Cookie": f"{CSRF_COOKIE_NAME}={token}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        yield post
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# None of these may reach the client as a dropped connection.
MALFORMED_BODIES = [
    b"{not json",
    b"{}",
    b'{"index": "abc"}',
    b'{"index": null}',
    b'{"index": 1.5}',
    b'{"index": true}',
    b"[]",
]


@pytest.mark.parametrize("body", MALFORMED_BODIES)
def test_the_release_route_answers_400_on_a_malformed_body(body):
    gate = PositionGate()
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))
        with _serving() as post:
            status, payload = post("/crossover/v2/position-ready", body)
        assert status == 400, payload
        assert json.loads(payload)  # an error body, not an empty close
        # The hold survives the refusal.
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))


def test_the_release_route_answers_409_on_a_stale_index():
    gate = PositionGate()
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))
        with _serving() as post:
            status, payload = post(
                "/crossover/v2/position-ready", b'{"index": 9, "attempt": 4}',
            )
            assert status == 409, payload
            assert json.loads(payload)["code"] == "capture_slot_busy"
            ok_status, ok_payload = post(
                "/crossover/v2/position-ready", b'{"index": 4, "attempt": 4}',
            )
        assert ok_status == 200, ok_payload
        assert json.loads(ok_payload)["ok"] is True
        gate.gate(4, 4, _entry(7))  # no raise


def test_the_release_route_demands_an_index_it_can_check():
    gate = PositionGate()
    with _live_remote_slot(gate):
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))
        with pytest.raises(CrossoverV2Refused) as refused:
            correction_handlers._handle_crossover_v2_position_ready(_json_handler('{"index": 9, "attempt": 4}'))
        assert refused.value.code == "capture_slot_busy"
        with pytest.raises(CaptureBeginDeferred):
            gate.gate(4, 4, _entry(7))


def test_the_release_route_is_allowlisted_and_matches_the_minted_action():
    from jasper.web import (
        correction_setup,
    )

    assert POSITION_READY_ENDPOINT.endswith("/crossover/v2/position-ready")
    assert "/crossover/v2/position-ready" in correction_setup._POST_ROUTES


def test_a_tap_paced_session_registers_no_gate_at_all():
    from jasper.web import (
        correction_capture,
    )

    correction_capture._set_capture_slot(None)
    assert correction_capture._begin_capture_slot("crossover_v2:session")
    try:
        assert correction_capture._capture_position_gate is None
        capture = correction_capture._get_capture_slot_for("crossover_v2:")
        assert "position_pending" not in capture
    finally:
        correction_capture._set_capture_slot(None)
