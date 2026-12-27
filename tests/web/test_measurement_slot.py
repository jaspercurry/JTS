# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.active_speaker.capture import session_volume
from jasper.web import background_loop, measurement_volume

import asyncio
import concurrent.futures
import io
import inspect
import json
import logging
from contextlib import contextmanager
from types import SimpleNamespace
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from jasper.web import (
    measurement_page,
    measurement_setup,
)
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.run.capture_analysis import resolve_setup_calibration
from jasper.active_speaker.refusals import (
    CrossoverV2Refused, REASON_INTERNAL_ERROR, REASON_REGISTRY,
)
from jasper.active_speaker.run.capture_source import CaptureStopped, refusal_envelope
from jasper.active_speaker.run import host
from jasper.active_speaker.tune.apply import status as apply_status
from jasper.platform import systemd
from jasper.platform.systemd import no_hold

from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S, wait_until_sync
from tests._log_events import event_fields, event_records
from tests.slot_fixtures import post, prepared_run, slot as slot, start
from tests._web_test_helpers import make_csrf_session, request_with_csrf
from jasper.active_speaker import state_paths

def test_a_stop_holds_the_slot_until_the_runs_cleanup_ends(slot):
    cleanup_started, release_cleanup = threading.Event(), threading.Event()
    run = None

    async def walk():
        await asyncio.to_thread(run.signals.stop.wait)
        cleanup_started.set()
        await asyncio.to_thread(release_cleanup.wait)

    run = prepared_run(walk)
    try:
        start(slot, run)
        assert slot.stop()["status"] == "stopping"
        assert cleanup_started.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        slot.stage(prepared_run(session_id="run-2"))
        with pytest.raises(CrossoverV2Refused):
            slot.place(1, 1, "run-2", idle_hold=no_hold)
        assert slot.snapshot()["status"] == "stopping"
    finally:
        release_cleanup.set()
    wait_until_sync(lambda: slot.active_run() is None)
    slot.stop()
    assert slot.snapshot()["status"] == "stopped"

class _RecordingIdleHold:

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.active = 0
        self._held: list[object] = []  # so that only an explicit exit releases a hold

    def __call__(self, label: str):
        @contextmanager
        def _cm():
            self.events.append(("acquire", label))
            self.active += 1
            try:
                yield
            finally:
                self.active -= 1
                self.events.append(("release", label))

        self._held.append(held := _cm())
        return held

    @property
    def labels(self) -> list[str]:
        return [label for _kind, label in self.events]

def test_a_run_holds_the_idle_exit_until_it_ends(slot):
    idle_hold = _RecordingIdleHold()
    release_runner, runner_entered = threading.Event(), threading.Event()

    async def walk():
        runner_entered.set()
        await asyncio.to_thread(release_runner.wait)

    try:
        start(slot, prepared_run(walk), idle_hold)
        assert idle_hold.events == [("acquire", "capture:crossover_v2:session")]
        assert runner_entered.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        assert idle_hold.active == 1
    finally:
        release_runner.set()
    wait_until_sync(lambda: not idle_hold.active)
    ended = slot.snapshot()
    assert (ended["status"], ended["session_id"]) == ("complete", "run-1")
    assert idle_hold.events == [("acquire", "capture:crossover_v2:session"), ("release", "capture:crossover_v2:session")]

@pytest.mark.parametrize("exc,code,logged", [
    (RuntimeError("link timeout"), None, None),
    (MeasurementGraphRefused("measurement_candidate_required", {}), "measurement_candidate_required",
     "measurement_candidate_required"),
    (MeasurementGraphRefused("measurement_unregistered", {}), "measurement_unregistered", None),
    (CrossoverV2Refused("hold expired", code="position_hold_expired"), "position_hold_expired", "position_hold_expired"),
    (CrossoverV2Refused("unexpected: detail", code=REASON_INTERNAL_ERROR), REASON_INTERNAL_ERROR, None),
])
def test_a_failed_run_releases_the_idle_hold_and_only_an_unexpected_one_logs_a_traceback(
    slot, caplog, exc, code, logged,
):
    idle_hold = _RecordingIdleHold()

    async def walk():
        raise exc

    caplog.set_level(logging.INFO)
    start(slot, prepared_run(walk), idle_hold)
    wait_until_sync(lambda: slot.active_run() is None and not idle_hold.active)

    failure = slot.snapshot()
    assert (failure["status"], failure["ok"], failure["code"]) == ("failed", False, code)
    if code == "measurement_candidate_required":
        assert failure["next_action"] == REASON_REGISTRY[code].own_action
    if code == "measurement_unregistered":
        assert failure["error"] is REASON_REGISTRY[REASON_INTERNAL_ERROR].message
    (record,) = event_records(caplog, "correction.capture_failed")
    assert (record.exc_info is None) is (logged is not None)
    assert event_fields(caplog, "correction.capture_failed").get("code") == logged

def test_a_run_that_never_reaches_the_loop_drops_the_idle_hold(monkeypatch, slot):
    idle_hold = _RecordingIdleHold()

    def _refuse(coro, _loop):
        coro.close()
        raise RuntimeError("event loop is closed")

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _refuse)
    with pytest.raises(RuntimeError):
        start(slot, prepared_run(), idle_hold)
    assert idle_hold.events == [("acquire", "capture:crossover_v2:session"), ("release", "capture:crossover_v2:session")]
    assert (slot.active_run(), slot.snapshot()["status"]) == (None, "failed")

def test_the_first_placement_starts_the_run_under_the_servers_own_idle_hold(monkeypatch, slot):
    idle_hold = _RecordingIdleHold()
    slot.stage(prepared_run())
    answer, status = post("/crossover/v2/position-ready", {"index": 1, "attempt": 1}, idle_hold=idle_hold)
    assert (status, answer) == (200, {"ok": True, "capture": {"status": "awaiting_capture"}})
    wait_until_sync(lambda: idle_hold.events[1:])

    built: dict[str, object] = {}
    monkeypatch.setattr(systemd, "make_http_server", lambda _target, handler_cls: built.setdefault("cls", handler_cls))
    measurement_setup.make_server(("127.0.0.1", 0), idle_hold=idle_hold)
    assert built["cls"].idle_hold is idle_hold

@pytest.mark.parametrize("recovery", ["exact_restored", "failed", measurement_volume.RECOVERY_DEFERRED])
def test_a_session_recovers_a_stranded_volume_before_it_is_prepared(monkeypatch, slot, recovery):
    plan = SimpleNamespace(needs_recovery=True)
    calls = []
    real_prepare = host.prepare

    def recover():
        calls.append("recover")
        plan.needs_recovery = recovery != "exact_restored"
        return not plan.needs_recovery, recovery

    def prepare(raw, **kwargs):
        calls.append("prepare")
        return real_prepare(raw, **kwargs) if plan.needs_recovery else prepared_run()

    monkeypatch.setattr(session_volume, "_process_plan", plan)
    monkeypatch.setattr(measurement_volume, "recover", recover)
    monkeypatch.setattr(apply_status, "conductor_status", dict)
    monkeypatch.setattr(host, "prepare", prepare)

    answer, status = post("/crossover/v2/session", {"request": {}})

    assert calls == ["recover", "prepare"]
    if recovery == "exact_restored":
        assert (status, answer["capture"]["status"], answer["staged"]) == (200, "awaiting_join", {})
    else:
        assert (status, answer["code"]) == (400, "volume_unresolved")
        assert slot.snapshot() is None


def test_a_status_poll_names_the_applied_tune_and_its_round_and_compiles_no_graph(monkeypatch, tmp_path):
    """The open page asks every 5 s (#6674)."""
    from jasper.active_speaker.tune import compile as tune_compile
    from jasper.active_speaker.declaration.draft import load_design_draft
    from tests.apply_fixtures import prepare_candidate
    from tests.web.test_measurement_endpoints import _run6_measured_candidate, _seed_baseline_apply_environment

    topology, preset = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(state_paths, "sessions_dir", lambda: tmp_path / "sessions")
    applied = prepare_candidate(_run6_measured_candidate(preset), topology, tmp_path / "applied.yml",
                                design_draft=load_design_draft(topology=topology))
    (tmp_path / "baseline_profile.json").write_text(json.dumps({**applied, "status": "applied"}))
    monkeypatch.setattr(apply_status, "active_config_path_from_statefile", lambda: str(tmp_path / "applied.yml"))
    compiled = []
    monkeypatch.setattr(tune_compile, "compile_tuning_graph", lambda *_args, **_kwargs: compiled.append(1) or "")
    monkeypatch.setattr(measurement_page, "latest_banked_rounds",
                        lambda *_args, **_kwargs: {"speaker": {"next_action": {"id": "reset_timing"}}})

    envelope = measurement_page.envelope(measurement_page.status(None), "")

    assert (envelope["applied"]["state"], envelope["next_action"]["id"], compiled) == ("automatic", "reset_timing", [])

def test_a_stop_while_the_run_opens_is_kept(slot):
    async def walk():
        raise CaptureStopped("capture stopped") if run.signals.stop.is_set() else AssertionError("the Stop was lost")

    run = prepared_run(walk, opened=lambda: slot.stop())
    assert start(slot, run) == {"ok": True, "capture": {"status": "stopping"}}
    wait_until_sync(lambda: slot.active_run() is None)
    assert slot.snapshot()["status"] == "stopped"

def _time_out_after_start(monkeypatch, started: threading.Event) -> None:
    """run_async's timeout starts only once ``started`` is set, so it fires
    mid-coroutine, never before the task's first step."""
    schedule = asyncio.run_coroutine_threadsafe

    def schedule_then_wait_for_start(coro, loop):
        fut = schedule(coro, loop)
        assert started.wait(DEFAULT_SIGNAL_TIMEOUT_S)
        return fut

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", schedule_then_wait_for_start)

def test_run_async_timeout_returns_after_a_started_coroutine_drains(monkeypatch):
    started = threading.Event()
    finalized = threading.Event()

    async def body():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)
            finalized.set()

    _time_out_after_start(monkeypatch, started)
    with pytest.raises(concurrent.futures.TimeoutError):
        background_loop.run_async(body(), timeout=0.01)
    assert finalized.is_set()

def test_run_async_timeout_before_the_first_step_abandons_the_coroutine():
    loop = background_loop.ensure_loop()
    release_loop = threading.Event()
    ran = threading.Event()
    raised: list[BaseException] = []

    async def body():
        ran.set()

    coro = body()

    def call():
        try:
            background_loop.run_async(coro, timeout=0.01)
        except concurrent.futures.TimeoutError as exc:
            raised.append(exc)

    # Hold the loop past the join, so the timeout's cancel lands before the
    # task's first step and the caller must return without the loop.
    loop.call_soon_threadsafe(release_loop.wait, DEFAULT_SIGNAL_TIMEOUT_S)
    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    caller.join(timeout=5.0)
    returned = not caller.is_alive()
    release_loop.set()
    # One round trip, so the loop has run the cancelled task before the checks.
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(DEFAULT_SIGNAL_TIMEOUT_S)
    assert returned
    assert len(raised) == 1
    assert not ran.is_set()
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED

def test_ensure_loop_hands_concurrent_callers_one_running_loop(monkeypatch):
    prior_loop = background_loop._loop
    prior_thread = background_loop._loop_thread
    prior_running = background_loop._loop_running.is_set()
    before = {
        t for t in threading.enumerate() if t.name == "jasper-correction-loop"
    }
    background_loop._loop = None
    background_loop._loop_thread = None
    background_loop._loop_running.clear()

    open_the_gate = threading.Event()
    at_the_gate = threading.Semaphore(0)
    built: list = []
    real_run_loop = background_loop._run_loop

    def gated_run_loop(loop, running):
        built.append(loop)
        at_the_gate.release()
        open_the_gate.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        real_run_loop(loop, running)

    monkeypatch.setattr(background_loop, "_run_loop", gated_run_loop)

    workers = 8
    seen: list = []
    seen_lock = threading.Lock()

    def call_ensure_loop():
        loop = background_loop.ensure_loop()
        with seen_lock:
            seen.append(loop)

    threads = [
        threading.Thread(target=call_ensure_loop, daemon=True)
        for _ in range(workers)
    ]
    try:
        threads[0].start()
        assert at_the_gate.acquire(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        for thread in threads[1:]:
            thread.start()
        assert not at_the_gate.acquire(timeout=0.2), (
            "a caller inside the startup window started a second loop"
        )
        open_the_gate.set()
        for thread in threads:
            thread.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
            assert not thread.is_alive()
        assert len(built) == 1
        assert len(seen) == workers
        assert all(loop is seen[0] for loop in seen)
        assert seen[0].is_running()
        started = {
            t for t in threading.enumerate() if t.name == "jasper-correction-loop"
        } - before
        assert len(started) == 1
    finally:
        open_the_gate.set()
        background_loop._loop = prior_loop
        background_loop._loop_thread = prior_thread
        if prior_running:
            background_loop._loop_running.set()
        else:
            background_loop._loop_running.clear()
        for loop in built:
            loop.call_soon_threadsafe(loop.stop)
        for thread in threading.enumerate():
            if thread.name == "jasper-correction-loop" and thread not in before:
                thread.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        for loop in built:
            if not loop.is_running():
                loop.close()

def test_run_async_drain_alarm_keeps_owner_fail_closed(monkeypatch):
    started = threading.Event()
    cleanup_started = threading.Event()
    release_cleanup = threading.Event()
    drain_alarm = threading.Event()
    finished = threading.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await asyncio.to_thread(release_cleanup.wait)

    _time_out_after_start(monkeypatch, started)
    monkeypatch.setattr(
        background_loop,
        "RUN_ASYNC_CANCEL_DRAIN_TIMEOUT_S",
        0.01,
    )
    monkeypatch.setattr(
        background_loop,
        "log_event",
        lambda _logger, event, **_fields: (
            drain_alarm.set()
            if event == "correction.async_cancel_drain_timeout"
            else None
        ),
    )

    def invoke():
        try:
            background_loop.run_async(operation(), timeout=0.01)
        except concurrent.futures.TimeoutError:
            pass
        finally:
            finished.set()

    worker = threading.Thread(target=invoke, daemon=True)
    worker.start()
    try:
        assert cleanup_started.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        assert drain_alarm.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        assert not finished.is_set()
    finally:
        release_cleanup.set()
    assert finished.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
    worker.join(timeout=DEFAULT_SIGNAL_TIMEOUT_S)

def test_read_json_body_rejects_invalid_content_length():
    handler = measurement_setup._Handler.__new__(measurement_setup._Handler)
    handler.headers, handler.rfile = {"Content-Length": "not-a-number"}, io.BytesIO()
    with pytest.raises(measurement_setup.BadRequest, match="Content-Length"):
        handler._read_json()

def _post_with_csrf(base: str, path: str, data: bytes, **kwargs):
    kwargs.setdefault("session", make_csrf_session(base, page_path="/crossover"))
    return request_with_csrf(base, path, data, **kwargs)

def _start_server() -> tuple[ThreadingHTTPServer, str]:
    server = measurement_setup.make_server(("127.0.0.1", 0))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{port}"

def test_e2e_unknown_path_404s():
    server, base = _start_server()
    try:
        try:
            urllib.request.urlopen(f"{base}/nope")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        else:
            raise AssertionError("expected 404 for unknown path")
    finally:
        server.shutdown()
        server.server_close()

def test_e2e_invalid_json_returns_400():
    server, base = _start_server()
    try:
        _post_with_csrf(
            base,
            "/crossover/v2/position-ready",
            b"{not json",
            content_type="application/json",
            expect_status=400,
        )
    finally:
        server.shutdown()
        server.server_close()

def _stored_umik2(tmp_path, *, serial="000-0001"):
    """Establish a UMIK-2 calibration and remember it as the household mic."""
    from jasper.audio_measurement.mic import calibration
    from jasper.audio_measurement.mic.household import (
        household_mic_from_calibration,
        write_household_mic,
    )

    record = calibration.store_calibration(
        sign_convention="correction",
        text="20 -1\n100 0\n1000 1\n",
        provider="minidsp",
        model="minidsp_umik2",
        label="miniDSP UMIK-2",
        source="https://vendor.example/cal.txt",
        serial=serial,
        root=tmp_path / "cal",
    )
    write_household_mic(
        household_mic_from_calibration(record, serial=serial),
        path=tmp_path / "household_mic.json",
    )
    return record

def _setup_reference(record, *, model="minidsp_umik2"):
    """The reference shape the measurement source mints from the record."""
    return {
        "calibration": {
            "mode": "stored",
            "calibration_id": record.calibration_id,
            "model": model,
        },
    }

def test_setup_reference_resolves_the_remembered_calibration(tmp_path, monkeypatch):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    monkeypatch.setenv(
        "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(tmp_path / "household_mic.json"),
    )

    record = _stored_umik2(tmp_path)
    resolved = resolve_setup_calibration(_setup_reference(record), None)
    assert resolved is not None
    assert resolved.calibration_id == record.calibration_id

def test_setup_reference_resolves_an_uploaded_calibration(tmp_path, monkeypatch):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    monkeypatch.setenv(
        "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(tmp_path / "household_mic.json"),
    )
    from jasper.audio_measurement.mic import calibration
    from jasper.audio_measurement.mic.household import (
        household_mic_from_calibration,
        write_household_mic,
    )

    record = calibration.store_calibration(
        sign_convention="correction",
        text="20 -1\n100 0\n1000 1\n",
        provider="manual_upload",
        model="other",
        label="Lab mic",
        source="uploaded:lab.txt",
        root=tmp_path / "cal",
    )
    write_household_mic(
        household_mic_from_calibration(record),
        path=tmp_path / "household_mic.json",
    )
    resolved = resolve_setup_calibration(
        _setup_reference(record, model="other"), None,
    )
    assert resolved is not None
    assert resolved.calibration_id == record.calibration_id

@pytest.mark.parametrize(
    ("device", "expect_applied"),
    (
        ({"label": "iMM-6C"}, False),          # a DIFFERENT registered model
        ({"label": "UMIK-2 (2752:002b)"}, True),
        ({"label": "Some Unbranded Capture"}, True),  # nothing to contradict
        ({}, True),                            # no label reported
        (None, True),                          # no device offered at all
    ),
)
def test_setup_reference_refuses_a_different_mic(
    tmp_path, monkeypatch, device, expect_applied,
):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    household_path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(household_path))

    record = _stored_umik2(tmp_path)
    before = household_path.read_text()

    resolved = resolve_setup_calibration(_setup_reference(record), device)

    if expect_applied:
        assert resolved is not None
        assert resolved.calibration_id == record.calibration_id
    else:
        assert resolved is None
    assert household_path.read_text() == before  # never re-persisted either way

def test_setup_reference_mismatch_is_journalled(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    monkeypatch.setenv(
        "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(tmp_path / "household_mic.json"),
    )
    caplog.set_level(logging.WARNING, logger="jasper.audio_measurement.mic.household")

    record = _stored_umik2(tmp_path)
    resolve_setup_calibration(
        _setup_reference(record), {"label": "iMM-6C", "device_id": "dayton"},
    )
    fields = event_fields(caplog, "correction.calibration_device_identity_mismatch")
    assert fields["stored_model"] == "minidsp_umik2"

def test_setup_reference_without_a_calibration_resolves_to_nothing(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    monkeypatch.setenv(
        "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(tmp_path / "household_mic.json"),
    )

    assert resolve_setup_calibration(None, None) is None
    assert resolve_setup_calibration({}, None) is None
    assert resolve_setup_calibration({"calibration": {"mode": "none"}}, None) \
        is None

def test_a_stale_setup_reference_is_a_named_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    household_path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(household_path))

    with pytest.raises(ValueError, match="no longer available"):
        resolve_setup_calibration(
            {
                "calibration": {
                    "mode": "stored",
                    "calibration_id": "does-not-exist",
                    "model": "minidsp_umik2",
                },
            },
            None,
        )
    assert not household_path.exists()  # no write on a resolution miss

def test_a_setup_reference_without_an_id_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    monkeypatch.setenv(
        "JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(tmp_path / "household_mic.json"),
    )

    with pytest.raises(ValueError, match="calibration_id is required"):
        resolve_setup_calibration(
            {"calibration": {"mode": "stored", "model": "minidsp_umik2"}}, None,
        )

def test_e2e_correction_posts_require_csrf():
    server, base = _start_server()
    try:
        req = urllib.request.Request(
            f"{base}/crossover/reset",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req)
        except urllib.error.HTTPError as e:
            assert e.code == 403
        else:
            raise AssertionError("expected HTTP 403")
    finally:
        server.shutdown()
        server.server_close()

@pytest.mark.parametrize("code", [None, "unknown_refusal", "measure_box_not_ready"])
@pytest.mark.parametrize("explicit", [False, True])
def test_refusal_envelope_preserves_codes_and_classifies_at_most_once(code, explicit, monkeypatch):
    from jasper.active_speaker.capture import failures  # lazy: numpy import cost

    classified = []
    classify = failures.classify_program_failure

    def once(exc):
        classified.append(exc)
        return classify(exc)

    monkeypatch.setattr(failures, "classify_program_failure", once)
    exc = ValueError("request")
    if code is not None:
        exc.code = code
    body = refusal_envelope(code=code) if explicit else refusal_envelope(exc)
    assert len(classified) == (0 if explicit or code else 1)
    assert body["ok"] is False
    assert body["code"] == code
    assert set(body) == {"ok", "code", "next_action", "error"}
    assert isinstance(body["error"], str)
    if code == "measure_box_not_ready":
        assert body["next_action"]["id"] == "speaker_setup"
    else:
        assert body["next_action"] is None


def test_refusal_envelope_carries_an_independent_resolution_action():
    """The response action is a copy of the refusal's registry action."""

    from jasper.active_speaker.refusals import (
        CrossoverV2Refused, REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID, REASON_REGISTRY,
    )

    refused = CrossoverV2Refused(
        "copy", code=REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID,
    )
    assert refusal_envelope(refused)["next_action"] == (
        REASON_REGISTRY[REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID].next_action
    )
    # Mutating the response body must not reach back into the registry.
    action = refusal_envelope(refused)["next_action"]
    assert action is not None
    action["href"] = "/tampered/"
    assert REASON_REGISTRY[REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID].next_action[
        "href"
    ] == "/sound/speaker/#driver-safety-issues"

    assert refusal_envelope(CrossoverV2Refused("no code"))["next_action"] is None
    assert refusal_envelope(ValueError("not ours"))["next_action"] is None
