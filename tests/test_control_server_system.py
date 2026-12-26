# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Route tests for ``jasper.control.handlers.system``."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from jasper.accessories import status as accessory_status
from jasper.cli import doctor as doctor_mod
from jasper.cli.doctor import _harness as doctor_harness
from jasper.control import server as srv_mod
from jasper.control import service_restart, state_aggregate
from jasper.control.handlers import peering
from jasper.control.handlers import system as system_routes
from jasper.control.server import _make_handler
from jasper.local_sources.registry import local_source_audio_refresh_units
from jasper.measurement_window.window import MEASUREMENT_FANIN_LABEL
from jasper.platform import restart_broker, systemd_probe
from jasper.platform.doctor_contract import (
    REASON_REFRESH_FAILED,
    REASON_SNAPSHOT_PENDING,
    REASON_SNAPSHOT_UNAVAILABLE,
)
from jasper.platform.service_units import JASPER_VOICE_SERVICE
from jasper.platform.source_intent_units import USB_COUPLING_UNIT, unit_action_timeout_sec
from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S
from tests._cue_spy import SpyCues
from tests._log_events import event_fields, event_records
from tests._wake_loop import wake_loop_for_tests
from tests.audio_health_fixtures import _compose, _outputd
from tests.control_server_fixtures import (
    FakeHaStatus,
    _explicit_passive_output_topology as _explicit_passive_output_topology,
    _get,
    _isolate_household_secret as _isolate_household_secret,
    _post,
    _record_broker,
    _recording_popen,
    server_with_coordinator as server_with_coordinator,
)
from tests.test_wire_contracts import _STATE_KEY_SETS, _state_payload


@pytest.fixture
def get(server_with_coordinator):
    return lambda path: _get(f"{server_with_coordinator[0]}{path}")


@pytest.fixture
def post(server_with_coordinator):
    return lambda path, body=None: _post(f"{server_with_coordinator[0]}{path}", body or {})


@pytest.fixture
def serve():
    """Serves a handler of its own, for a test that hands it a sampler."""
    servers = []

    def start(**options) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("127.0.0.1", 1234, "/nonexistent.sock", **options))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_healthz(get):
    assert get("/healthz") == (200, {"ok": True})


# --- /system/diagnostics: a cached report, refreshed by a root oneshot -------------------------


@pytest.fixture
def diagnostics(monkeypatch, tmp_path, get):
    """Asks for the report. ``age`` is the snapshot's, ``started_ago`` that of a run by this process."""
    path = tmp_path / "doctor-result.json"
    monkeypatch.setattr(system_routes, "DOCTOR_RESULT_PATH", str(path))

    def ask(*, age=None, stamp=True, started_ago=None, active_state="activating", start_ok=True, report=None):
        if age is not None:
            at = time.time() - age
            path.write_text(json.dumps({"fails": 0, "warns": 0, "results": [],
                                        "generated_at_epoch": at if stamp else None, **(report or {})}))
            # Only a report without a stamp of its own is as old as its file.
            os.utime(path, (at, at) if not stamp else (at - 4000.0, at - 4000.0))
        monkeypatch.setattr(system_routes, "_diagnostics_refresh_started_at",
                            None if started_ago is None else time.monotonic() - started_ago)
        monkeypatch.setattr(systemd_probe, "unit_state", lambda query, _unit, **_kw: systemd_probe.UnitState(
            query=query, word=active_state))
        calls = _record_broker(monkeypatch, ok=start_ok)
        status, body = get("/system/diagnostics")
        assert status == 200
        assert calls in ([], [("start", ["jasper-doctor-json.service"], 5.0, True)])
        return body, len(calls)

    return ask


def test_a_fresh_report_is_served_as_it_is_and_runs_no_doctor(monkeypatch, diagnostics):
    ran = []
    for target, name in ((subprocess, "run"), (subprocess, "Popen"), (doctor_mod, "main"), (doctor_mod, "render_json"),
                         # `run_async` reads this name from `_harness`.
                         (doctor_harness, "_build_doctor_checks")):
        monkeypatch.setattr(target, name, lambda *_a, _name=name, **_kw: ran.append(_name))
    report = {"fails": 1, "warns": 1, "results": [{"name": "camilla config", "status": "fail", "detail": "d1"},
                                                  {"name": "journal", "status": "warn", "detail": "d2"}]}
    body, starts = diagnostics(age=5.0, report=report)
    assert {key: body[key] for key in report} == report
    assert (body["stale"], body["refreshing"], starts, ran) == (False, False, 0, [])
    assert body["cache_age_seconds"] < 60.0


@pytest.mark.parametrize(("started_ago", "active_state", "starts"), [
    (None, "activating", 1),
    # The dashboard asks every 2 s and a run takes tens of seconds.
    (5.0, "activating", 0),
    # The snapshot is younger than the run: it is the output of that run.
    (300.0, "activating", 1),
    # Past the start timeout of the unit nothing can still run.
    (601.0, "activating", 1),
    # A run that died before it wrote leaves no snapshot; systemd knows. An
    # answer that cannot be read must not become a start per request.
    (5.0, "failed", 1), (5.0, None, 0), (5.0, "", 0),
])
def test_a_stale_report_starts_one_run_at_a_time(diagnostics, started_ago, active_state, starts):
    body, started = diagnostics(age=700.0 if started_ago == 601.0 else 120.0, started_ago=started_ago, active_state=active_state)
    assert (body["stale"], body["refreshing"], started) == (True, True, starts)


def test_a_report_without_a_stamp_is_as_old_as_its_file(diagnostics):
    before = time.time() - 4000.0
    body, _ = diagnostics(age=4000.0, stamp=False)
    assert body["generated_at_epoch"] == pytest.approx(before, abs=30.0)
    assert body["cache_age_seconds"] > 3000.0
    assert body["stale"] is True


def test_a_refresh_that_cannot_start_is_a_row_in_the_table(diagnostics):
    body, _ = diagnostics(age=120.0, start_ok=False, report={"results": [{"name": "cached", "status": "ok", "detail": "old"}]})
    assert (body["stale"], body["refreshing"], body["fails"]) == (True, False, 1)
    assert [(row["name"], row["status"], row.get("reason")) for row in body["results"]] == [
        ("cached", "ok", None), ("jasper-doctor refresh", "fail", REASON_REFRESH_FAILED)]


@pytest.mark.parametrize(("start_ok", "status", "reason"), [
    (True, "warn", REASON_SNAPSHOT_PENDING), (False, "fail", REASON_SNAPSHOT_UNAVAILABLE)])
def test_a_missing_report_is_a_row_in_the_table(diagnostics, start_ok, status, reason):
    body, _ = diagnostics(start_ok=start_ok)
    assert (body["stale"], body["refreshing"], body["fails"]) == (True, start_ok, 0 if start_ok else 1)
    assert [(row["name"], row["status"], row["reason"]) for row in body["results"]] == [("jasper-doctor", status, reason)]


# --- /system actions: each one goes to the restart broker ------------------------------------------


@pytest.mark.parametrize("started", [True, False])
def test_system_usb_latency_saves_the_mode_then_starts_the_coupling_unit(monkeypatch, post, started):
    """The coupling pass reads the saved mode."""
    calls = _record_broker(monkeypatch, ok=started)
    saved, marked = [], []
    monkeypatch.setattr(system_routes, "write_requested_mode", lambda mode: saved.append((mode, len(calls))))
    monkeypatch.setattr(system_routes, "_mark_usb_latency_applying", marked.append)

    status, body = post("/system/usb-latency", {"mode": "high"})

    assert saved == [("high", 0)]
    assert calls == [("start", [USB_COUPLING_UNIT], unit_action_timeout_sec(USB_COUPLING_UNIT, "start"), False)]
    if started:
        assert (status, body["mode"], marked) == (200, "high", ["high"])
    else:
        assert (status, body["code"], body["selected_mode"], marked) == (502, "usb_latency_apply_failed", "high", [])


@pytest.mark.parametrize("verb", ["reboot", "poweroff"])
@pytest.mark.parametrize("broker", ["up", "dead"])
def test_a_reboot_is_recorded_and_works_without_the_broker(monkeypatch, post, caplog, verb, broker):
    """The record tells a reboot from the dashboard from one by the watchdog."""
    spawned: list[list[str]] = []
    if broker == "up":
        calls = _record_broker(monkeypatch)
    else:
        def no_socket(*_args, **_kwargs):
            raise restart_broker.BrokerUnavailable("no such file")

        monkeypatch.setattr(restart_broker, "request_restart", no_socket)
        monkeypatch.setattr(restart_broker.subprocess, "Popen", _recording_popen(spawned))
        # The fallback has the same gate as the broker.
        monkeypatch.setattr(restart_broker, "_power_verb_uids", lambda: (os.geteuid(),))

    with caplog.at_level(logging.INFO, logger="jasper.control.handlers._base"):
        status, body = post(f"/system/{verb}")

    assert (status, body["action"], body["status"]) == (202, verb, "accepted")
    if broker == "up":
        assert calls == [(verb, [], 5.0, True)]
    else:
        assert spawned == [["systemctl", verb]]
    assert event_fields(caplog, "system.action")["action"] == verb
    record = json.loads(Path(os.environ["JASPER_REBOOT_RECORD_DIR"], "reboot_record.json").read_text())
    assert (record["cause"], record["detail"]) == ("requested", verb)


@pytest.mark.parametrize(("provider", "parked", "broker_ok", "code"), [
    ("", False, True, 409), ("openai", True, True, 409), ("openai", False, True, 202), ("openai", False, False, 502)])
def test_system_voice_restart_uses_shared_gates(monkeypatch, post, provider, parked, broker_ok, code):
    calls = []
    monkeypatch.setattr(service_restart, "read_active_provider", lambda: provider)
    monkeypatch.setattr(service_restart, "local_sources_allowed", lambda: (not parked, "bonded_follower" if parked else ""))
    monkeypatch.setattr(service_restart, "manage_units", lambda *units, **_kw: calls.append(units) or {"ok": broker_ok})
    status, body = post("/system/restart/voice")
    assert status == code
    assert calls == ([] if code == 409 else [(JASPER_VOICE_SERVICE,)])
    if code == 502:
        assert body["code"] == "system_restart_failed"
    else:
        assert (body["restart"], body["skipped_units"]) == (
            ("skipped", [JASPER_VOICE_SERVICE]) if code == 409 else ("ran", []))


CAMILLA, RENDERERS = "jasper-camilla.service", list(local_source_audio_refresh_units())


@pytest.mark.parametrize(("answers", "code", "accepted", "group"), [
    ({}, 202, [CAMILLA, *RENDERERS], {"skipped_units": []}),
    # 5: this box never installed it. Any other refusal is a failure of that unit alone.
    ({RENDERERS[0]: 5}, 202, [CAMILLA, *RENDERERS[1:]], {"skipped_units": [RENDERERS[0]]}),
    ({RENDERERS[0]: 1}, 502, [CAMILLA, *RENDERERS[1:]], {"failed_units": [RENDERERS[0]]}),
])
def test_restart_audio_asks_for_each_unit_on_its_own(monkeypatch, post, answers, code, accepted, group):
    calls = _record_broker(monkeypatch, unit_rc=answers)
    status, body = post("/system/restart/audio")
    # A source that does not run is not started.
    assert calls == [("restart", [CAMILLA], 5.0, True)] + [("try-restart", [unit], 5.0, True) for unit in RENDERERS]
    assert (status, body["accepted_units"]) == (code, accepted)
    assert body.items() >= group.items()
    assert body.get("ok", False) is (code == 202)


def test_restart_audio_says_that_camilla_refused(monkeypatch, post):
    _record_broker(monkeypatch, ok=False)
    status, body = post("/system/restart/audio")
    assert (status, body["code"], body["action"]) == (502, "system_restart_failed", "restart-audio")
    assert (body["failed_verb"], body["failed_units"]) == ("restart", [CAMILLA])
    assert body.get("ok") is not True


def test_restart_audio_keeps_the_renderers_of_a_follower_parked(monkeypatch, post):
    """Nor does it touch the USB gadget, which can carry the management network."""
    monkeypatch.setattr(peering, "pair_follower_leader_addr", lambda: "jts.local")
    calls = _record_broker(monkeypatch)
    assert post("/system/restart/audio")[0] == 202
    units = {unit for _verb, asked, _timeout, _no_block in calls for unit in asked}
    assert CAMILLA in units
    assert units.isdisjoint({"librespot.service", "shairport-sync.service", "jasper-usbsink.service",
                             "jasper-usbgadget.service"})


def test_restart_audio_carries_the_topology_gate_refusal_into_its_202(monkeypatch, post, tmp_path):
    """A 202 is "systemd took the job", not "the speaker plays" (ADR-0283)."""
    record = tmp_path / "gate.state"
    record.write_text("refused_utc=2026-09-10T00:00:00Z\nreason=topology_mismatch\naction=run the hardware reconciler\n")
    monkeypatch.setenv("JASPER_CAMILLA_TOPOLOGY_GATE_STATE", str(record))
    _record_broker(monkeypatch)
    status, body = post("/system/restart/audio")
    assert status == 202
    assert body["topology_gate"].items() >= {
        "reason": "topology_mismatch", "action": "run the hardware reconciler"}.items()
    record.unlink()
    assert "topology_gate" not in post("/system/restart/audio")[1]


# --- /system/snapshot ----------------------------------------------------------------------------------


def test_system_snapshot_shares_the_samplers_health_and_reads_outputd_once(serve):
    """One reader per fact (ADR-0233 rule 1)."""
    health, outputd, reads = _compose(selected="usbsink", ladder="l0_locked"), _outputd(), []

    class Sampler:
        def snapshot(self) -> dict:
            return health

        def airplay_snapshot(self) -> dict:
            return {"status": "ok", "reason": "clean"}

        def outputd_snapshot(self) -> dict:
            reads.append(1)
            return copy.deepcopy(outputd)

    status, body = _get(serve(sampler=None, audio_health_sampler=Sampler(), ha_status_cache=FakeHaStatus()) + "/system/snapshot")
    assert (status, body["audio_health"], len(reads)) == (200, health, 1)
    assert body["outputd"]["watchdog"] == outputd["watchdog"]


@pytest.mark.parametrize(("reader", "section"), [
    ("jasper.control.handlers.system.read_env_file", "build"),
    ("jasper.control.transport_eligibility.snapshot", "transport_park"),
    ("jasper.control.state_aggregate.active_speaker_output_safety_snapshot", "active_speaker_output_safety"),
    ("jasper.voice.provider_state.read_active_provider", "voice_provider"),
    ("jasper.control.state_aggregate.speaker_name_section", "speaker_name"),
])
def test_system_snapshot_one_failing_section_does_not_drop_the_payload(monkeypatch, get, reader, section):
    def fail(*_args, **_kwargs):
        raise IndexError("boom")

    monkeypatch.setattr(reader, fail)
    status, body = get("/system/snapshot")
    assert (status, body[section]) == (200, None)
    assert "home_assistant" in body


HA = {"configured": True, "connected": True, "url": "http://homeassistant.local:8123", "instance_name": "Home",
      "version": "2026.5.1", "error": None}


@pytest.mark.parametrize("answer", [
    None, HA, {**HA, "connected": False, "instance_name": None, "version": None, "error": "Couldn't reach Home Assistant"}],
    ids=["not-configured", "connected", "unreachable"])
def test_system_snapshot_carries_the_home_assistant_status(monkeypatch, get, answer):
    if answer is not None:
        monkeypatch.setenv("JASPER_TEST_HA_STATUS_JSON", json.dumps(answer))
    status, body = get("/system/snapshot")
    assert (status, body["home_assistant"]) == (200, answer or FakeHaStatus().snapshot())
    assert {"build", "audio_health"} <= set(body)


# --- /state -----------------------------------------------------------------------------------------------


@pytest.fixture
def volume(monkeypatch, tmp_path):
    path = tmp_path / "speaker_volume.json"
    monkeypatch.setenv("JASPER_VOLUME_STATE_PATH", str(path))
    return lambda **fields: path.write_text(json.dumps({"listening_level": 73, "main_volume_db": -13.5, **fields}))


def test_state_with_every_daemon_down_still_answers(monkeypatch, tmp_path, get, volume):
    volume()
    # jasper-control is not restarted when the person switches the provider or
    # a barge-in flag, so its own environment is stale.
    provider = tmp_path / "voice_provider.env"
    provider.write_text("JASPER_VOICE_PROVIDER=openai\nJASPER_OPENAI_MODEL=gpt-realtime-2\nJASPER_BARGE_IN_OPENAI=1\n")
    monkeypatch.setenv("JASPER_VOICE_PROVIDER_FILE", str(provider))
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", "gemini")

    status, body = get("/state")

    assert status == 200
    voice, audio = body["voice"], body["audio"]
    assert (voice["provider"], voice["provider_status"], voice["provider_error"]) == ("openai", "configured", None)
    assert (voice["reachable"], voice["session_active"]) == (False, False)
    assert voice["barge_in"].items() >= {"enabled": True, "count_session": None, "last_at": None}.items()
    assert audio["listening_level_percent"] == 73
    for key in ("main_volume_db", "playback_rms_dbfs", "playback_peak_dbfs", "clipped_samples", "camilla_active_config_path"):
        assert audio[key] is None
    # Only mux knows which source plays.
    assert (body["outputd"], body["active_source"]) == (None, None)


def test_a_temporary_mute_is_zero_percent(get, volume):
    volume(listening_level=60, pre_mute_level=60, mute_token="remote-mute")
    assert get("/state")[1]["audio"]["listening_level_percent"] == 0


@pytest.mark.parametrize("refuse_spawns", [False, True])
def test_state_wire_key_set_is_the_pinned_set(monkeypatch, get, volume, refuse_spawns):
    """What a client receives is what tests/test_wire_contracts.py pins (ADR-0233)."""
    if refuse_spawns:
        def refuse(*_args, **_kwargs):
            raise AssertionError("/state must not depend on a spawned process")

        for target, name in ((subprocess, "run"), (subprocess, "Popen"), (asyncio, "create_subprocess_exec"),
                             (asyncio, "create_subprocess_shell")):
            monkeypatch.setattr(target, name, refuse)
    status, body = get("/state")
    assert (status, set(body)) == (200, _STATE_KEY_SETS[()])


async def test_state_section_read_past_the_deadline_reports_unavailable(monkeypatch, tmp_path):
    """One deadline bounds the whole payload, not just the daemon fan-out."""
    released = threading.Event()
    monkeypatch.setattr(state_aggregate, "_read_output_hardware", lambda: released.wait(timeout=30) and {})
    monkeypatch.setattr(state_aggregate, "_STATE_AGGREGATE_BUDGET_SEC", 0.5)
    started = time.monotonic()
    try:
        payload = await _state_payload(monkeypatch, tmp_path)
    finally:
        released.set()
    assert time.monotonic() - started < 15.0
    assert set(payload) == _STATE_KEY_SETS[()]
    assert payload["audio"]["output_hardware"] is None


@pytest.mark.parametrize("source", ["spotify", "idle", MEASUREMENT_FANIN_LABEL, None])
async def test_state_active_source_is_muxs_answer(monkeypatch, tmp_path, source):
    """Neither a voice session nor the health sampler names another source."""
    mux = None if source is None else {"active_source": source}

    async def voice_status(*_args, **_kwargs):
        return {"state": "SESSION"}

    async def mux_status(*_args, **_kwargs):
        return mux

    health = {"overall": {"status": "ok", "active_source": "usbsink"}}
    payload = await _state_payload(
        monkeypatch, tmp_path, voice_socket_command=voice_status, mux_socket_command=mux_status,
        audio_health_snapshot=lambda: health)
    assert (payload["active_source"], payload["source_selection"]) == (source, mux)
    assert payload["voice"]["session_active"] is True
    assert payload["audio_health"] == health


async def test_state_outputd_section_drops_the_chip_ref_write_ring():
    """About 25 KB that no reader of /state uses."""
    writer = {"active": True, "recent_writes": [{"frames_written": 128}], "recent_writes_capacity": 256}

    async def status(_path, *_args, **_kwargs):
        return {"reference_outputs": {"chip_ref_writer": writer}}

    body = await state_aggregate.outputd_status(local_status_json=status)
    assert body["reference_outputs"]["chip_ref_writer"] == {
        key: value for key, value in writer.items() if key != "recent_writes"}


def test_each_field_that_the_voice_daemon_reports_is_published_or_withheld(monkeypatch, get):
    """/state.voice is built by hand: a new field is otherwise lost in silence."""
    # With cues, else a field that only a configured daemon reports is not seen.
    reported = set(wake_loop_for_tests(cues=SpyCues()).session_status())
    published, withheld = state_aggregate._VOICE_STATUS_PUBLISHED_KEYS, state_aggregate._VOICE_STATUS_WITHHELD_KEYS
    assert published.isdisjoint(withheld)
    assert reported == published | withheld

    async def status(*_args, **_kwargs):
        return {key: f"the {key}" for key in reported} | {"state": "WAKE"}

    monkeypatch.setattr(srv_mod, "_voice_socket_command", status)
    voice = get("/state")[1]["voice"]
    assert (voice["reachable"], voice["session_active"]) == (True, False)
    nested = state_aggregate._VOICE_STATUS_NESTED_FIELDS
    assert {voice["barge_in"][field] for field in nested} == {f"the {key}" for key in nested.values()}
    direct = published - set(nested.values())
    assert {"wake_legs", "tool_packs", "endpointer", "push_to_talk", "push_to_talk_only", "last_turn_ms", "music_dbfs"} <= direct
    assert {key: voice[key] for key in direct} == {key: f"the {key}" for key in direct}


@pytest.mark.parametrize(("armed", "connected", "reason"), [
    (True, False, "disconnected"), (False, None, "link_unknown")])
def test_state_reports_each_registered_remote_while_voice_is_parked(monkeypatch, get, tmp_path, armed, connected, reason):
    """Voice stays parked on a box without a microphone until a remote is armed (ADR-0372)."""
    source = "JASPER_MANUAL_MIC_SOURCES=wiim_remote_2=udp:9892\n"
    monkeypatch.setenv("JASPER_ACCESSORY_MIC_ENV_FILE", str(tmp_path / "accessory-mics.env"))
    for name in ("accessory-adapters.env", *(["accessory-mics.env"] if armed else [])):
        (tmp_path / name).write_text(source)
    monkeypatch.setattr(accessory_status, "snapshot", lambda *_args: {"published": True, "bridges": {
        "wiim_remote_2": {"restarts": 0, "last_error": None, "link": {"connected": connected, "subscribed": False}}}})
    voice = get("/state")[1]["voice"]
    assert voice["reachable"] is False
    assert voice["push_to_talk"] == {"wiim_remote_2": {"armed": armed, "ready": False, "not_ready": reason}}


def _camilla(monkeypatch, **readings) -> None:
    """A CamillaController whose reads answer ``readings``; without any, each one hangs."""

    class Controller:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __getattr__(self, name):
            async def read(*, best_effort=False):
                if not readings:
                    await asyncio.sleep(5)
                return readings.get(name)

            return read

    monkeypatch.setattr("jasper.camilla.client.CamillaController", Controller)


@pytest.mark.parametrize(("rms", "peak", "published_rms", "published_peak"), [
    ([float("-inf"), -32.1234], [float("nan"), -3.456], [None, -32.12], [None, -3.46]),
    # #2668: an active crossover on four outputs publishes four levels.
    ([-108.03, -1000.0, -108.03, -1000.0], [-105.81, -1000.0, -105.81, -1000.0],
     [-108.03, -1000.0, -108.03, -1000.0], [-105.81, -1000.0, -105.81, -1000.0]),
])
def test_state_publishes_the_level_of_each_playback_channel(monkeypatch, get, rms, peak, published_rms, published_peak):
    _camilla(monkeypatch, get_volume_db=-12.345, get_playback_rms_all=rms, get_playback_peak_all=peak, get_clipped_samples=7)
    audio = get("/state")[1]["audio"]
    assert (audio["main_volume_db"], audio["clipped_samples"]) == (-12.35, 7)
    assert (audio["playback_rms_dbfs"], audio["playback_peak_dbfs"]) == (published_rms, published_peak)


def test_a_camilla_that_accepts_but_never_answers_costs_its_own_section(monkeypatch, get, caplog):
    _camilla(monkeypatch)
    monkeypatch.setattr(state_aggregate, "_CAMILLA_PROBE_TIMEOUT_SEC", 0.05)
    with caplog.at_level("DEBUG", logger="jasper.control.state_aggregate"):
        status, body = get("/state")
    assert status == 200
    assert {body["audio"][key] for key in ("main_volume_db", "playback_rms_dbfs", "clipped_samples")} == {None}
    assert "source_selection" in body
    assert event_records(caplog, "state.camilla_probe_failed")


async def test_a_probe_past_its_own_ceiling_fails_the_aggregate_loudly(monkeypatch, caplog):
    """A worker that hangs forever would let an overload cause a supervisor reboot."""
    _camilla(monkeypatch)
    monkeypatch.setattr(state_aggregate, "_CAMILLA_PROBE_TIMEOUT_SEC", 30.0)
    monkeypatch.setattr(state_aggregate, "_STATE_AGGREGATE_BUDGET_SEC", 0.1)
    with caplog.at_level("WARNING", logger="jasper.control.state_aggregate"), pytest.raises(asyncio.TimeoutError):
        await state_aggregate.get_state(camilla_host="127.0.0.1", camilla_port=1234, voice_socket_path="/nonexistent.sock")
    assert event_records(caplog, "state.aggregate_timeout")


async def test_state_keeps_working_when_audio_health_snapshot_raises(monkeypatch, tmp_path):
    def raising() -> dict:
        raise RuntimeError("audio monitor failed")

    payload = await _state_payload(monkeypatch, tmp_path, audio_health_snapshot=raising)
    assert payload["audio_health"] is None
    assert "ts" in payload


def test_state_502_when_aggregator_raises(monkeypatch, get):
    async def boom(**_kwargs):
        raise RuntimeError("aggregator broken")

    monkeypatch.setattr(srv_mod, "_get_state", boom)
    status, body = get("/state")
    assert status == 502
    assert "error" in body


def test_state_concurrent_requests_share_one_aggregate(monkeypatch, serve):
    started, release, calls = threading.Event(), threading.Event(), []

    async def aggregate(**_kwargs):
        calls.append(1)
        started.set()
        assert release.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
        return {"calls": len(calls)}

    monkeypatch.setattr(srv_mod, "_get_state", aggregate)
    base = serve()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_get, f"{base}/state")
        try:
            assert started.wait(timeout=DEFAULT_SIGNAL_TIMEOUT_S)
            second = pool.submit(_get, f"{base}/state")
            time.sleep(0.05)
        finally:
            release.set()
        assert first.result() == second.result() == (200, {"calls": 1})
