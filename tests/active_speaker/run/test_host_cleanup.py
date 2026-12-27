# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""What a run leaves behind on the real host, however it ends."""
from __future__ import annotations

import asyncio
import json
import signal
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from jasper.active_speaker.capture import session_volume, wired_stimulus
from jasper.active_speaker.capture.session_volume import SessionVolumePlan
from jasper.active_speaker.declaration import commission_preset, draft as design_draft
from jasper.active_speaker.declaration.driver_safety import compute_driver_safety_profile
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.plan import speaker_inputs
from jasper.active_speaker.refusals import CrossoverV2Refused, exception_detail
from jasper.active_speaker.run import host, preflight_facts, runner as run_runner, state as run_state
from jasper.active_speaker.run.capture_source import CaptureStopped
from jasper.active_speaker.run.host import bind_walk
from jasper.active_speaker.run.position_gate import PositionGate
from jasper.active_speaker.takes.manifest import RUN_MANIFEST_FILENAME
from jasper.active_speaker.tune import base as tune_base
from jasper.active_speaker.tune.bank import bank_candidate
from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidate
from jasper.audio_measurement.mic.wired_capture import WiredRecorder
from jasper.audio_measurement.stimulus import playback, program as stimulus_program
from jasper.output import topology_store
from jasper.platform.systemd import no_hold
from tests._log_events import event_fields
from tests.active_speaker.capture.test_measurement_door import ENTRY_CONFIG, box as box
from tests.active_speaker.declaration.test_driver_safety import _manual_settings
from tests.active_speaker.run.test_host import _device, _quiet_probe
from tests.active_speaker.run.test_preflight import _MIC, ready_facts
from tests.active_speaker_fixtures import epique_preset, mono_output_topology
from tests.measurement_session_fixtures import HOUSEHOLD_DB, FakeSeams, _isolated_v2_state as _isolated_v2_state
from tests.slot_fixtures import post, slot as slot
from tests.wired_capture_fixtures import frames_bytes

QUIET, TOO_LOUD = 2 ** 20, 2 ** 30  #: S32 samples


class _RoomPcm:
    """A microphone that hears one steady level until it is closed."""

    def __init__(self) -> None:
        self.level, self.closed = QUIET, False

    def read(self):
        time.sleep(0.001)
        return 256, frames_bytes([(self.level, self.level), (-self.level, -self.level)] * 128)

    def close(self) -> None:
        self.closed = True


class _Speaker:
    """Runs a request through the real host and slot. The fakes are CamillaDSP, the
    microphone's PCM, the player's command and the analysis of a take."""

    def __init__(self, monkeypatch, tmp_path, box, slot) -> None:
        self.box, self.slot, self.sessions = box, slot, tmp_path / "sessions"
        self.entry = (tmp_path / ENTRY_CONFIG).read_text()
        self.players: list[asyncio.subprocess.Process] = []
        self.pcms: list[_RoomPcm] = []
        self.on_play = lambda nth: None
        self.play_s = lambda nth: 0.08
        monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(self.sessions))
        topology = mono_output_topology(card_id="DAC8")
        profile = compute_driver_safety_profile(topology, manual_settings=_manual_settings(), driver_research=None)
        base = bank_candidate(MeasuredCrossoverCandidate(
            program_id="test", analysis={"measurement_status": "unmeasured"},
            role_attenuations_db={"woofer": 0, "tweeter": 0}, source_preset=epique_preset()))
        self.status = {"active": True, "setup": {"status": "ready"}, "targets": {"drivers": [
            {key: target[key] for key in ("role", "target_fingerprint")} for target in active_driver_targets(topology)]}}
        spawn = asyncio.create_subprocess_exec

        async def spawned(*args, **kwargs):
            self.players.append(await spawn(*args, **kwargs))
            self.on_play(len(self.players))
            return self.players[-1]

        for owner, name, value in (
            (topology_store, "load_output_topology", lambda *a, **k: topology),
            (commission_preset, "resolve_commission_preset", lambda *_: epique_preset()),
            (speaker_inputs, "ensure_crossover_preview_ready", lambda *_: None),
            (design_draft, "load_design_draft", lambda **_: {"driver_safety_profile": profile}),
            (tune_base, "baseline_candidate_id", lambda: base.fingerprint),
            (preflight_facts, "read_preflight_facts", lambda plan, **_: ready_facts(plan)),
            (session_volume, "_process_plan", SessionVolumePlan(state_path=tmp_path / "session_volume.json")),
            (host, "_wired_mic", lambda _: _device()),
            (host, "resolved_household_sensitivity", lambda _: _MIC),
            (host, "bind_production_analyze", lambda **_: FakeSeams(verify=_quiet_probe).analyze),
            (run_runner, "POSITION_HOLD_POLL_S", 0.01),
            (wired_stimulus, "WIRED_POST_ROLL_S", 0.01),
            (wired_stimulus, "make_wired_recorder", self._recorder),
            (playback, "correction_play_argv", lambda _: ["sleep", str(self.play_s(len(self.players) + 1))]),
            (asyncio, "create_subprocess_exec", spawned),
        ):
            monkeypatch.setattr(owner, name, value)

    def _recorder(self, _device, **limits):
        def pcm():
            self.pcms.append(_RoomPcm())
            return self.pcms[-1]
        return WiredRecorder("fake:pcm", channels=2, pcm_factory=pcm, **limits)

    def prepare(self):
        return host.prepare({"request": {"program": "speaker", "poses": [0, 20], "level_db": -20}},
                            status=self.status, camilla_factory=lambda: self.box)

    def run(self, on_placement=lambda index: None) -> None:
        """Play one run to its end and answer each placement it asks for."""
        self.slot.stage(self.prepare())
        self.slot.place(1, 1, None, idle_hold=no_hold)
        deadline, seen = time.monotonic() + 20, None
        while self.slot.active_run() is not None:
            assert time.monotonic() < deadline, self.slot.snapshot()
            pending = (self.slot.snapshot() or {}).get("position_pending")
            if pending and pending["index"] != seen:
                seen = pending["index"]
                on_placement(seen)
                self.slot.place(seen, pending["attempt"], None, idle_hold=no_hold)
            time.sleep(0.005)

    def bundle_states(self) -> list[str]:
        return [json.loads(path.read_text())["state"] for path in self.sessions.glob("*/info.json")]


@pytest.fixture
def speaker(monkeypatch, tmp_path, box, slot):
    return _Speaker(monkeypatch, tmp_path, box, slot)


@pytest.mark.parametrize("moment, tones", [
    ("tone", 1), ("tone", 5), ("set_volume_db", 0), ("set_active_config_raw", 0), ("write_program_wav", 0),
    ("placement", 4), ("finish_round", 5)],
    ids=["first tone", "last tone", "fader write", "graph load", "render", "placement", "save"])
def test_a_stop_cuts_the_tone_and_gives_the_speaker_back(monkeypatch, speaker, slot, box, moment, tones):
    stops, writes = [], []

    def stop(*_):
        if not stops:
            stops.append(slot.stop()["status"])

    if moment == "tone":
        speaker.play_s = lambda nth: 3 if nth == tones else 0.08
        speaker.on_play = lambda nth: stop() if nth == tones else None
    elif moment == "write_program_wav":
        def slow_write(*args):
            stop()
            time.sleep(0.3)  # longer than the end of a run that does not wait for the file
            writes.append(speaker.bundle_states())
            return real_write(*args)

        real_write = stimulus_program.write_program_wav
        monkeypatch.setattr(stimulus_program, moment, slow_write)
    elif moment != "placement":
        owner = host if moment == "finish_round" else box
        real = getattr(owner, moment)
        monkeypatch.setattr(owner, moment, lambda *args, **kwargs: stop() or real(*args, **kwargs))
    speaker.run(on_placement=stop if moment == "placement" else lambda index: None)

    ended = slot.snapshot()
    assert stops == ["stopping"] and len(speaker.players) == tones
    assert (ended["status"], ended["run"]["fault"]) == (
        ("complete", None) if moment == "finish_round" else ("stopped", "user_stopped"))
    manifest, = speaker.sessions.rglob(RUN_MANIFEST_FILENAME)
    assert json.loads(manifest.read_text())["status"] == ("complete" if moment == "finish_round" else "partial")
    assert writes == ([["open"]] if moment == "write_program_wav" else [])
    assert [player.returncode for player in speaker.players] == (
        [0] * (tones - 1) + [-signal.SIGKILL] if moment == "tone" else [0] * tones)
    assert all(pcm.closed for pcm in speaker.pcms)
    assert (box.volume_db, box.live) == (HOUSEHOLD_DB, speaker.entry)
    assert not session_volume.session_volume_plan().needs_recovery
    assert speaker.bundle_states() == ["closed"]


def test_the_spl_stop_kills_the_player_and_ends_the_run(speaker, slot, box):
    speaker.play_s = lambda nth: 3
    speaker.on_play = lambda nth: setattr(speaker.pcms[-1], "level", TOO_LOUD)
    speaker.run()
    assert (slot.snapshot()["status"], slot.snapshot()["run"]["fault"]) == ("failed", "spl_ceiling_exceeded")
    assert [player.returncode for player in speaker.players] == [-signal.SIGKILL]
    assert (box.volume_db, box.live) == (HOUSEHOLD_DB, speaker.entry)


def test_a_start_during_a_run_leaves_the_live_round_open(speaker, slot):
    seen = []

    def start_twice(_index):
        slot.stage(speaker.prepare())
        with pytest.raises(CrossoverV2Refused):
            slot.stage(speaker.prepare())
        seen.append(speaker.bundle_states())

    speaker.run(on_placement=start_twice)
    assert seen == [["open"]]
    assert speaker.bundle_states() == ["closed"]


def test_a_run_past_its_time_limit_plays_nothing_though_no_page_polls(monkeypatch, speaker, slot):
    monkeypatch.setattr(host, "wall_clock_ceiling_s", lambda _: 1e-6)
    speaker.run()
    assert (slot.snapshot()["status"], slot.snapshot()["run"]["fault"]) == ("failed", "session_ceiling_expired")
    assert speaker.players == []


def test_start_over_during_a_run_leaves_no_record_of_it(speaker, slot):
    speaker.run(on_placement=lambda _: post("/crossover/reset"))
    assert slot.snapshot()["run"]["fault"] == "user_stopped"
    assert run_state.load() is None
    assert speaker.bundle_states() == ["open"]


@pytest.mark.parametrize("failure", [CaptureStopped, RuntimeError, asyncio.CancelledError])
async def test_a_state_write_that_fails_does_not_replace_how_the_run_ended(monkeypatch, caplog, failure):
    monkeypatch.setattr(run_runner, "run_plan", AsyncMock(side_effect=failure()))
    end = Mock(side_effect=OSError(28, "disk full"))
    monkeypatch.setattr(run_state, "end", end)
    walk = bind_walk(
        SimpleNamespace(session_id="run"), door=SimpleNamespace(isolation=None),
        signals=run_runner.RunSignals(), ceiling_s=30,
        manifest=None, request=None, captures=None, grade=None, position_gate=PositionGate(),
    )
    with pytest.raises(failure):
        await walk()
    assert end.call_args.kwargs["detail"] == exception_detail(failure())
    failed = event_fields(caplog, "correction.crossover_v2_terminal_persist_failed")
    assert (failed["terminal"], failed["reason"]) == (failure.__name__, "OSError")
