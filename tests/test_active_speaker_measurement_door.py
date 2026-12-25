# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The kernel path an operator door rides: what it takes, and what it gives back."""

from __future__ import annotations

from jasper.web import correction_crossover_v2_evidence as v2evidence
from jasper.measurement_window import window as coordinator
from jasper.measurement_window.window import MeasurementWindowError

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any
from types import SimpleNamespace

import pytest

from jasper.active_speaker.crossover_v2.door import (
    REFUSE_NO_VOLUME_OWNER,
    REFUSE_SESSION_LIVE,
    MeasurementDoorRefused,
    bind_measurement_graph,
    isolation_hold,
    level_window,
)
from jasper.active_speaker.crossover_v2.session_graph import MeasurementSessionGraph
from jasper.active_speaker.crossover_v2.volume_claim import MeasurementVolumeClaim, OwnerVolumeDoor
from jasper.active_speaker.measurement_emit import MeasurementGraphProfile, compile_tuning_graph
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverCandidate
from jasper.active_speaker.session_volume_plan import (
    SessionVolumePlan,
    live_measurement_session,
)
from jasper.camilla.volume_owner import VolumeOwner, install_volume_owner, volume_owner
from tests.active_speaker_fixtures import mono_output_topology
from tests.crossover_v2_fixtures import HOUSEHOLD_DB, FakeCam, _preset
from tests._async_wait import wait_signalled
from tests.test_crossover_v2_tuning_scope import BASS_EXTENSION, _trial_candidate
from jasper.active_speaker.crossover_section import sections_by_role

ENTRY_CONFIG = "entry.yml"
VOLUME_STATE = "session_volume.json"
#: What the door gives back, in order (ADR-0510).
GIVE_BACK = [
    pytest.param((MeasurementVolumeClaim, "release"), id="claim"),
    pytest.param((SessionVolumePlan, "close"), id="volume plan"),
    pytest.param((MeasurementSessionGraph, "restore"), id="graph"),
]


@pytest.fixture(autouse=True)
def applied_reference(monkeypatch):
    candidate = MeasuredCrossoverCandidate(program_id="test", analysis={"measurement_status": "unmeasured"}, role_attenuations_db={"woofer": 0, "tweeter": 0}, source_preset=_preset())
    monkeypatch.setattr("jasper.active_speaker.crossover_v2.door.find_banked_candidate",
                        lambda *a, **kw: SimpleNamespace(candidate=candidate))


#: The isolation window itself, before a fixture swaps it out.
REAL_WINDOW = coordinator.measurement_window


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A speaker with a fake DSP, a real owner, and no isolation to acquire."""

    class _NoWindow:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    monkeypatch.setattr(coordinator, "measurement_window", lambda **kw: _NoWindow())
    entry = tmp_path / ENTRY_CONFIG
    entry.write_text("devices: {}\n", encoding="utf-8")
    cam = FakeCam(entry, volume_db=HOUSEHOLD_DB)
    install_volume_owner(
        VolumeOwner(
            set_fader_db=lambda db: cam.set_volume_db(db, best_effort=True),
            get_fader_db=lambda: cam.get_volume_db(best_effort=True),
        )
    )
    try:
        yield cam
    finally:
        install_volume_owner(None)


def _profile() -> MeasurementGraphProfile:
    """The applied speaker, in the PROTECTED-NEUTRAL shape a door always emits."""
    preset = _preset()
    return MeasurementGraphProfile(
        preset=preset,
        topology=mono_output_topology(),
        role_channels={"woofer": 0, "tweeter": 1},
        playback_device="plughw:CARD=Loopback,DEV=0",
        protection_sections_by_role=sections_by_role(preset.crossover_regions),
    )


@asynccontextmanager
async def _door(tmp_path, cam, **overrides: Any):
    """Compose the door the same way ``measurement_door`` used to (now inlined:
    no product caller was left that needed the composed wrapper itself, only
    the ``isolation_hold`` + ``level_window`` primitives it wired together).
    """
    kwargs: dict[str, Any] = {
        "profile": _profile(),
        "spl_monitor": object(),
        "measurement_volume_db": -20.0,
        "camilla_factory": lambda: cam,
        "action": "measuring",
        "config_dir": tmp_path,
        "volume_state_path": tmp_path / VOLUME_STATE,
    }
    kwargs.update(overrides)
    graph = bind_measurement_graph(
        kwargs["profile"], camilla_factory=kwargs["camilla_factory"], config_dir=kwargs["config_dir"],
    )
    async with isolation_hold(
        graph=graph, camilla_factory=kwargs["camilla_factory"], action=kwargs["action"],
        volume_state_path=kwargs["volume_state_path"],
    ) as hold:
        async with level_window(
            kwargs["measurement_volume_db"], hold=hold, spl_monitor=kwargs["spl_monitor"],
        ) as window:
            yield window


async def test_the_door_installs_a_measurement_graph_and_puts_the_entry_back(
    tmp_path, box,
):
    """The whole point: the speaker is held, then left exactly as it was found."""
    async with _door(tmp_path, box):
        assert box.loaded, "no measurement graph reached the DSP"
        assert box.loaded[-1] != (tmp_path / ENTRY_CONFIG).read_text()
        assert box.volume_db == pytest.approx(-20.0)

    assert box.loaded[-1] == (tmp_path / ENTRY_CONFIG).read_text()
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)


@pytest.mark.parametrize(("parked", "pauses", "reason"), [
    (False, 1, "voice_pause_failed"), (False, 2, "voice_lease_lost"), (True, 0, None)],
    ids=["pause refused", "pause lost", "voice-input-absent"])
async def test_where_voice_runs_a_lost_voice_pause_ends_the_run_into_its_restore(
        tmp_path, box, monkeypatch, parked, pauses, reason):
    """Where jasper-voice is expected to run, the door holds voice strictly."""
    marker = tmp_path / "voice-input-absent"
    if parked:
        marker.write_text("reason=no_mic\n")
    monkeypatch.setenv("JASPER_VOICE_INPUT_ABSENT_MARKER", str(marker))
    events: list = []
    played = asyncio.Event()

    async def voice(_path, cmd, **_kwargs):
        if parked:
            raise FileNotFoundError("jasper-voice is parked")
        if cmd == "MEASURE_PAUSE" and events.count("pause") + 1 >= pauses:
            if events.count("pause"):
                # A renewal is lost once a take has played, never by a timer racing the door's opening.
                await played.wait()
            events.append("lost")
            raise RuntimeError("voice pause lost")
        events.append("pause" if cmd == "MEASURE_PAUSE" else cmd)
        return {"state": "WAKE"} if cmd == "STATUS" else {"result": "ok", "drained": True}

    async def isolation(**_kwargs):
        return None

    async def hold(_path, body):
        return 200, {"measurement": {"active": True, "owner": body.get("owner")}}

    monkeypatch.setattr(coordinator, "measurement_window", REAL_WINDOW)
    monkeypatch.setattr(coordinator, "_voice_uds_command", voice)
    monkeypatch.setattr(coordinator, "_acquire_measurement_gate", isolation)
    monkeypatch.setattr(coordinator, "_release_measurement_gate", isolation)
    monkeypatch.setattr(coordinator, "_measurement_hold_command", hold)
    monkeypatch.setattr(coordinator, "MEASUREMENT_LEASE_REFRESH_SEC", 0)

    async def run():
        async with _door(tmp_path, box):
            for _ in range(20):
                events.append(("play", box.volume_db))
                played.set()
                await asyncio.sleep(0)

    if reason is None:
        await run()
        assert events.count(("play", -20.0)) == 20
    else:
        with pytest.raises(MeasurementWindowError) as caught:
            await run()
        assert caught.value.reason == reason and ("play", -20.0) not in events[events.index("lost"):]
        assert (("play", -20.0) in events) is (pauses > 1) and events.count(("play", -20.0)) < 20
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)
    assert box.loaded[-1:] == ([] if pauses == 1 else [(tmp_path / ENTRY_CONFIG).read_text()])


@pytest.mark.parametrize("failing", [None, *GIVE_BACK])
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_a_body_that_raises_still_gives_the_speaker_back(tmp_path, box, monkeypatch, error, failing):
    """The give-back is a ``finally``, and the body's failure, a cancel included,
    is what propagates, also when a give-back step fails after it (ADR-0510).
    """
    raised = error()
    if failing is not None:
        step = getattr(*failing)

        async def failing_step(*args, **kwargs):
            await step(*args, **kwargs)
            raise RuntimeError("give-back")

        monkeypatch.setattr(*failing, failing_step)
    with pytest.raises(error) as caught:
        async with _door(tmp_path, box):
            raise raised

    assert caught.value is raised
    assert box.loaded[-1] == (tmp_path / ENTRY_CONFIG).read_text()
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)


@pytest.mark.parametrize("slow", GIVE_BACK)
async def test_a_second_cancel_during_the_give_back_still_gives_the_speaker_back(tmp_path, box, monkeypatch, slow):
    """The give-back is shielded: a cancel that lands while the door gives the
    speaker back cannot strand the fader at measurement level, or the speaker on
    a measurement graph (ADR-0179)."""
    entered, giving_back = asyncio.Event(), asyncio.Event()
    step = getattr(*slow)

    async def slow_step(*args, **kwargs):
        giving_back.set()
        await asyncio.sleep(0.01)
        return await step(*args, **kwargs)

    monkeypatch.setattr(*slow, slow_step)

    async def measure():
        async with _door(tmp_path, box):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(measure())
    await wait_signalled(entered, "the door opened", producer=task)
    task.cancel()
    await wait_signalled(giving_back, "the give-back began", producer=task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert box.loaded[-1] == (tmp_path / ENTRY_CONFIG).read_text()
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)
    assert not SessionVolumePlan(state_path=tmp_path / VOLUME_STATE).needs_recovery


async def test_every_give_back_step_runs_and_the_first_failure_surfaces(tmp_path, box, monkeypatch):
    """A claim release and a plan close that both fail after doing their work:
    both ran, and the first failure is the one raised (ADR-0179)."""
    class ReleaseFailed(Exception):
        pass

    class CloseFailed(Exception):
        pass

    release, close = MeasurementVolumeClaim.release, SessionVolumePlan.close

    async def failing_release(self):
        await release(self)
        raise ReleaseFailed

    async def failing_close(self, *args, **kwargs):
        await close(self, *args, **kwargs)
        raise CloseFailed

    monkeypatch.setattr(MeasurementVolumeClaim, "release", failing_release)
    monkeypatch.setattr(SessionVolumePlan, "close", failing_close)
    with pytest.raises(ReleaseFailed):
        async with _door(tmp_path, box):
            pass

    assert box.loaded[-1] == (tmp_path / ENTRY_CONFIG).read_text()
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)
    assert not SessionVolumePlan(state_path=tmp_path / VOLUME_STATE).needs_recovery


async def test_the_interlock_refuses_before_anything_is_taken(tmp_path, box):
    """A live measurement elsewhere: refused, with nothing touched."""
    busy = "another measurement holds the speaker"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "jasper.active_speaker.session_volume_plan.live_measurement_session",
            lambda **kw: busy,
        )
        with pytest.raises(MeasurementDoorRefused) as caught:
            async with _door(tmp_path, box):
                pytest.fail("the door opened under a live measurement")

    assert caught.value.reason == REFUSE_SESSION_LIVE
    assert caught.value.detail == busy
    assert box.loaded == []
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)


async def test_a_process_with_no_fader_owner_refuses_rather_than_minting_one(
    tmp_path, box,
):
    """No owner is a WIRING defect, and the door says so instead of writing."""
    install_volume_owner(None)

    with pytest.raises(MeasurementDoorRefused) as caught:
        async with _door(tmp_path, box):
            pytest.fail("the door opened with no fader owner")

    assert caught.value.reason == REFUSE_NO_VOLUME_OWNER
    assert box.loaded == []


async def test_a_cancel_inside_the_open_leaves_no_durable_record(tmp_path, box):
    """B1: ``plan.open`` persists BEFORE it writes, so a cancel there must drain."""
    reached = asyncio.Event()
    release = asyncio.Event()
    real_set = box.set_volume_db

    async def _hang(db: float, best_effort: bool = True) -> bool:
        reached.set()
        await release.wait()
        return await real_set(db, best_effort=best_effort)

    box.set_volume_db = _hang

    async def _run() -> None:
        async with _door(tmp_path, box):
            pytest.fail("the door opened through a cancelled fader write")

    task = asyncio.ensure_future(_run())
    await wait_signalled(reached, "the fader write began", producer=task)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    state_path = tmp_path / VOLUME_STATE
    assert SessionVolumePlan(state_path=state_path).needs_recovery is False
    assert live_measurement_session(state_path=state_path, action="measuring") is None
    assert box.volume_db == pytest.approx(HOUSEHOLD_DB)


@pytest.mark.parametrize("fault", ["the fader does not move", "the graph is refused", "the graph took, its answer was lost"])
async def test_a_door_that_fails_to_open_leaves_the_speaker_as_it_found_it(tmp_path, box, monkeypatch, fault):
    """An open that fails part-way gives back what it took, and a fader that cannot
    be confirmed costs no graph load (ADR-0179, ADR-0510)."""
    load, measured = box.set_active_config_raw, []

    async def stuck(_db, **_kwargs):
        return True

    async def failing_load(config, **kwargs):
        if measured:
            return await load(config, **kwargs)
        measured.append(config)
        if fault == "the graph is refused":
            return False
        await load(config, **kwargs)
        raise RuntimeError(fault)

    if fault == "the fader does not move":
        monkeypatch.setattr(box, "set_volume_db", stuck)
    monkeypatch.setattr(box, "set_active_config_raw", failing_load)
    with pytest.raises(RuntimeError):
        async with _door(tmp_path, box):
            pytest.fail("the door opened")

    assert len(measured) == (fault != "the fader does not move")
    assert box.live in (None, (tmp_path / ENTRY_CONFIG).read_text())
    assert box.volume_db == HOUSEHOLD_DB
    assert not SessionVolumePlan(state_path=tmp_path / VOLUME_STATE).needs_recovery


async def test_a_stale_record_from_a_crashed_run_does_not_lock_the_door(
    tmp_path, box,
):
    """N5: a crashed run's leftover is drained, not treated as a live session."""
    state_path = tmp_path / VOLUME_STATE
    crashed = SessionVolumePlan(
        state_path=state_path, wall_clock_ceiling_s=1.0, clock=lambda: 0.0,
    )
    owner = volume_owner()
    claim = MeasurementVolumeClaim(owner)
    await crashed.open(
        -20.0,
        OwnerVolumeDoor(
            owner,
            read_fader=lambda: box.get_volume_db(best_effort=False),
            claim=claim,
        ),
    )
    # The CLAIM dies with the process; only the durable record survives a
    # crash. Holding one here would make the leftover outrank the drain and
    # test a state no crash can produce.
    await claim.release()
    assert state_path.exists(), "the crashed run left no record to drain"

    async with _door(tmp_path, box):
        assert box.loaded

    assert box.loaded[-1] == (tmp_path / ENTRY_CONFIG).read_text()


def test_the_door_compiles_a_take_with_the_layers_its_purpose_clears(tmp_path, box):
    """The door compiles the named candidate with the layers the take's purpose
    clears emptied, as that take's own graph (ADR-0370)."""
    profile = _profile()
    candidate = replace(_trial_candidate(profile), bass_extension=BASS_EXTENSION)
    graph = bind_measurement_graph(profile, camilla_factory=lambda: box, config_dir=tmp_path, candidate=candidate)
    cleared = ("room_correction", "bass_extension")
    graph.select_scope("candidate", candidate.fingerprint, {}, cleared)

    played = graph.graph_yaml()

    assert played == compile_tuning_graph(profile, candidate=candidate, cleared_layers=cleared)
    assert played != compile_tuning_graph(profile, candidate=candidate)


def test_the_wizard_emits_through_the_shared_home(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from jasper.active_speaker.measurement_emit import emit_measurement_graph

    profile = _profile()
    playback = v2evidence.bind_production_play(
        camilla_factory=lambda: object(),
        evidence_store=SimpleNamespace(bundle_dir=tmp_path),
        capture_session_id="door_pin",
        topology=profile.topology, preset=profile.preset,
        role_channels=profile.role_channels,
        playback_device=profile.playback_device,
        safety_profile={}, role_targets={}, roles=(),
        protection_sections_by_role=profile.protection_sections_by_role,
        program_for_spec=lambda spec, level: None,
    )

    assert playback.graph.graph_yaml() == emit_measurement_graph(profile)


async def test_door_needs_a_watch_before_any_volume_write(tmp_path, box):
    with pytest.raises(MeasurementDoorRefused) as refused:
        async with _door(tmp_path, box, spl_monitor=None):
            pytest.fail("unwatched door yielded")
    assert refused.value.reason == "measure_spl_calibration_required"
    assert box.volume_db == HOUSEHOLD_DB
    assert box.loaded == []


@pytest.mark.parametrize("fail_body", [False, True])
async def test_a_window_gives_the_fader_back_and_the_hold_the_graph_after_it(tmp_path, box, fail_body):
    """See ADR-0510."""
    from jasper.audio_measurement.calibration import MicSensitivity
    from jasper.audio_measurement.wired_capture import WiredSplMonitor

    graph = bind_measurement_graph(_profile(), camilla_factory=lambda: box, config_dir=tmp_path)
    async def run():
        async with isolation_hold(graph=graph, camilla_factory=lambda: box, action="test",
                                  volume_state_path=tmp_path / VOLUME_STATE) as hold:
            monitor = WiredSplMonitor(MicSensitivity(-12, 18, "1234"), 80, 0)
            async with level_window(-20, hold=hold, spl_monitor=monitor) as door:
                assert door.spl_monitor is monitor
                assert (box.volume_db, len(box.loaded)) == (-20, 1)
            assert (box.volume_db, len(box.loaded)) == (HOUSEHOLD_DB, 1)
            if fail_body:
                raise RuntimeError()
    if fail_body:
        with pytest.raises(RuntimeError):
            await run()
    else:
        await run()
    assert len(box.loaded) == 2
    assert box.volume_db == HOUSEHOLD_DB
    assert box.loaded[-1] == (tmp_path / ENTRY_CONFIG).read_text()
