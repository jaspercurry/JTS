# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from tests._async_wait import wait_signalled
from tests._log_events import event_field_maps, event_fields
from tests.volume_coordinator_fixtures import (
    _assert_persisted,
    _FakeBackend,
    _FakeCamilla,
    _owned_coord,
    _real_coord,
    _use_real_pushes,
    measurement_hold_served as measurement_hold_served,
    pushes as pushes,
)

from jasper.camilla import client as camilla
from jasper.camilla.volume_owner import ClaimKind, VolumeClaimRefused, VolumeOwner, volume_owner
from jasper.control.volume_ops import with_coordinator
from jasper.local_sources import spotify_router as spotify_router_mod
from jasper.local_sources.music_sources import Source
from jasper.local_sources.spotify_accounts import Account
from jasper.local_sources.spotify_router import AccountClient, Router
from jasper.measurement_window import voice_lease as voice_measurement
from jasper.measurement_window.voice_lease import MEASUREMENT_AUTOCLEAR_SEC
from jasper.platform.control_client import ControlError
from jasper.volume import volume_process
from jasper.volume.volume_coordinator import VolumeCoordinator
from jasper.volume.volume_curve import percent_to_db
from jasper.volume.volume_echo import ECHO_WINDOW_SEC
from jasper.volume.volume_persistence import VolumePersistence
from jasper.volume.volume_scales import listening_level_to_spotify_percent, spotify_percent_to_listening_level
from jasper.volume.volume_state import VolumeState
from jasper.web import sound_profile_apply

AIRPLAY, BLUETOOTH, SPOTIFY, USB = (
    {key: True} for key in ("aplactive", "btactive", "spotactive", "usbsinkactive"))
FLOOR_DB = percent_to_db(0)


@pytest.fixture
def make(tmp_path):
    """Builds (coordinator, Camilla, store); each one shares the record on disk."""
    return lambda **options: _real_coord(tmp_path, **options)


def _db(percent: int):
    return pytest.approx(percent_to_db(percent))


# --- a level goes to the carrier of the active source -------------------------------------


@pytest.mark.parametrize("level", [0, 50, 100])
def test_spotify_round_trip(level):
    assert spotify_percent_to_listening_level(listening_level_to_spotify_percent(level)) == level


@pytest.mark.parametrize(("active", "selected", "source"), [
    ({}, None, Source.IDLE),
    (AIRPLAY, None, Source.AIRPLAY),
    (BLUETOOTH, None, Source.BLUETOOTH),
    (USB, None, Source.USBSINK),
    (SPOTIFY, None, Source.SPOTIFY),
    # Several renderers can report active during a mux transition window.
    (AIRPLAY | SPOTIFY | BLUETOOTH, None, Source.AIRPLAY),
    (AIRPLAY | USB, None, Source.AIRPLAY),
    # Mux decides (ADR-0150), even against the probes' own first pick.
    (SPOTIFY, "airplay", Source.AIRPLAY),
    (AIRPLAY | SPOTIFY, "spotify", Source.SPOTIFY),
    (AIRPLAY, "spotify", Source.SPOTIFY),
    # Mux holds its last answer across a handoff, so "idle" is true idle. Only
    # a fan-in test-lease label, which is not a source, asks the probes.
    (SPOTIFY, "idle", Source.IDLE),
    (SPOTIFY, "correction", Source.SPOTIFY),
    (RuntimeError("probe failed"), None, Source.IDLE),
])
async def test_a_level_goes_to_the_carrier_of_the_active_source(make, pushes, active, selected, source):
    coord, cam, _ = make(active=active, selected=selected, db=-25.0)
    assert await coord.active_source() is source

    await coord.set_listening_level(40)

    # JTS never writes the slider of a sender other than Spotify.
    pushed = source is Source.SPOTIFY
    assert pushes.spotify == ([40] if pushed else [])
    assert cam.set_calls == ([] if pushed else [_db(40)])
    # Only the active source's reading counts, and Spotify's is our own echo.
    for other in (Source.AIRPLAY, Source.USBSINK, Source.SPOTIFY):
        # The second one repeats the level that was just stored.
        for _ in range(2):
            accepted = await coord.observe_source_volume(other, 30)
            assert accepted is (other is source and not pushed)


async def test_zero_is_a_hard_mute_and_the_volume_comes_back_before_the_sound(make):
    coord, cam, persistence = make(db=-20.0)
    await coord.set_listening_level(0)
    assert (cam.set_calls, cam.muted) == ([_db(0)], True)
    _assert_persisted(persistence, level=0, db=FLOOR_DB)
    await coord.set_listening_level(75)
    assert cam.events[-2:] == [("volume", _db(75)), ("mute", False)]


@pytest.mark.parametrize("active", [SPOTIFY, {}], ids=["push", "camilla"])
async def test_adjusting_moves_from_the_current_level_and_stays_in_range(make, pushes, active):
    coord, cam, _ = make(active=active, level=50)
    levels = [await coord.adjust_listening_level(delta) for delta in (15, 200, -300, 4)]
    assert levels == [65, 100, 0, 4]
    assert coord.get_listening_level() == 4
    assert pushes.spotify == (levels if active else [])
    if not active:
        assert cam.set_calls == [_db(level) for level in levels]


@pytest.mark.parametrize(("devices", "write", "delivered"), [
    (None, None, False),
    ("hang", None, False),
    ([{"name": "Phone", "id": "p1"}], None, False),
    ([{"name": "JTS", "id": "jts-1"}], RuntimeError("write failed"), False),
    ([{"name": "JTS", "id": "jts-1"}], None, True),
], ids=["no-account", "hung", "no-match", "write-raises", "ok"])
async def test_a_spotify_push_that_is_not_delivered_leaves_camilla_on_guard(make, monkeypatch, devices, write, delivered):
    """The real push; every other test stubs it."""
    monkeypatch.setattr(spotify_router_mod, "DEVICES_TIMEOUT_SEC", 0.05)
    release = threading.Event()

    def answer():
        if devices == "hang":
            release.wait(timeout=10.0)
            return {"devices": []}
        return {"devices": devices}

    sp = MagicMock(devices=answer, volume=MagicMock(side_effect=write))
    _use_real_pushes(monkeypatch)
    router = Router(clients={"primary": AccountClient(account=Account(name="primary"), sp=sp)}, default_name="primary")
    coord, cam, _ = make(active=SPOTIFY, spotify_device_name="JTS", spotify_router=router if devices else None)
    try:
        await asyncio.wait_for(coord.set_listening_level(55), timeout=5.0)
    finally:
        release.set()

    assert cam.set_calls == ([] if delivered else [_db(55)])
    # Only a delivered push makes the next reading our echo.
    assert await coord.observe_source_volume(Source.SPOTIFY, 30) is (not delivered)
    if delivered:
        assert sp.volume.call_args.args == (listening_level_to_spotify_percent(55),)


async def test_a_change_while_camilla_is_down_is_remembered(make):
    """A remote twist can arrive during a 2 s Camilla restart."""
    coord, cam, persistence = make()
    cam.unavailable = True
    assert await coord.set_listening_level(70) == 70
    assert (coord.get_listening_level(), cam.set_calls) == (70, [])
    _assert_persisted(persistence, level=70)
    cam.unavailable = False
    await coord.set_listening_level(40)
    assert cam.set_calls == [_db(40)]


# --- mute ------------------------------------------------------------------------------------


async def test_mute_then_unmute(make, pushes):
    coord, cam, persistence = make(active=SPOTIFY)
    await coord.set_listening_level(70)
    assert await coord.mute() == 70
    assert (pushes.spotify[-1], cam.muted, coord.is_muted()) == (0, True, True)
    # The remembered level is the restore target; a surface shows 0%.
    state = coord.get_volume_state()
    assert (coord.get_listening_level(), state.effective_percent, state.restore_percent) == (70, 0, 70)
    record = persistence.load()
    assert (record.listening_level, record.pre_mute_level) == (70, 70)
    assert await coord.unmute() == 70
    assert (pushes.spotify[-1], cam.muted, coord.is_muted()) == (70, False, False)


async def test_unmute_without_prior_mute_uses_fallback(make):
    coord, _, _ = make(active=SPOTIFY)
    assert await coord.unmute(fallback_level=50) == 50


@pytest.mark.parametrize("delivered", [True, False])
async def test_a_reading_from_before_the_mute_cannot_cancel_it(make, pushes, delivered):
    """jasper-control mutes; the observer of another process reads the slider."""
    pushes.ok = delivered
    control, _, _ = make(active=SPOTIFY)
    observer, _, persistence = make(active=SPOTIFY)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_the_mute_push(_source: Source, level: int) -> None:
        if level == 0:
            started.set()
            await release.wait()

    pushes.hook = hold_the_mute_push
    await control.set_listening_level(60)
    mute = asyncio.create_task(control.mute())
    await wait_signalled(started, "mute push began", producer=mute)

    # The slider still shows 60%: the reading waits for the mute to finish.
    observation = asyncio.create_task(observer.observe_source_volume(Source.SPOTIFY, 60))
    await asyncio.sleep(0)
    assert observation.done() is False
    release.set()
    await mute

    def state() -> tuple:
        current = observer.get_volume_state()
        return current.effective_percent, current.restore_percent, current.mute_token is None

    assert (await observation, state()) == (False, (0, 60, False))
    # The renderer's own 0% is the mute and keeps the level to restore.
    assert (await observer.observe_source_volume(Source.SPOTIFY, 0), state()) == (True, (0, 60, False))
    record = persistence.load()
    assert (record.listening_level, record.pre_mute_level) == (60, 60)
    # After that zero a level is a person at the slider.
    assert (await observer.observe_source_volume(Source.SPOTIFY, 65), state()) == (True, (65, None, True))


async def test_push_observer_requires_zero_for_each_new_mute_token(make):
    """Confirmation from an older mute cannot authorize a newer transition."""
    observer, _, writer = make(active=SPOTIFY, level=60)
    writer.save_mute_state(60, "mute-a")
    assert await observer.observe_source_volume(Source.SPOTIFY, 0) is True

    # An unmute and a second mute, both between two polls.
    writer.save_mute_state(None, None)
    writer.save_listening_level(60)
    writer.save_mute_state(60, "mute-b")

    assert await observer.observe_source_volume(Source.SPOTIFY, 60) is False
    assert observer.get_volume_state() == VolumeState(60, 60, "mute-b")
    assert observer.get_volume_state().effective_percent == 0


# --- a source reports its own volume -----------------------------------------------------------


@pytest.mark.parametrize(("active", "selected", "db", "muted", "level", "observed", "after"), [
    (AIRPLAY, None, 0.0, False, 70, 30, 30),
    (USB, None, 0.0, False, 80, 45, 45),
    # The host unmutes; mux may select USB while the raw activity probe is quiet.
    (USB, None, -50.0, True, 0, 75, 75),
    ({}, "usbsink", -50.0, True, 0, 75, 75),
    # The level is known already, but the fader or the mute drifted.
    (USB, None, -20.0, False, 0, 0, 0),
    (USB, None, FLOOR_DB, False, 0, 0, 0),
    (USB, None, -20.0, False, 50, 50, 50),
    (USB, None, -20.0, False, 50, 150, 100),
    (USB, None, 0.0, False, 50, -20, 0),
])
async def test_a_senders_slider_moves_the_camilla_master(make, active, selected, db, muted, level, observed, after):
    """ADR-0206."""
    published = []

    async def publish(context):
        published.append(context.downstream_db)

    coord, cam, persistence = make(
        active=active, selected=selected, db=db, level=level, volume_context_publisher=publish)
    persistence.save_now(db)
    cam.muted = muted
    source = Source.AIRPLAY if active is AIRPLAY else Source.USBSINK

    assert await coord.observe_source_volume(source, observed) is True

    assert coord.get_listening_level() == after
    # The volume comes before the sound.
    assert cam.events[-2:] == [("volume", _db(after)), ("mute", False)] if after else (cam._db, cam.muted) == (_db(0), True)
    _assert_persisted(persistence, level=after, db=round(percent_to_db(after), 2))
    assert published == [_db(after)]


async def test_a_reading_inside_the_echo_window_is_our_own_write(make, monkeypatch, pushes):
    """A poll right after a write can also show the state from before it."""
    coord, _, persistence = make(active=SPOTIFY)
    await coord.set_listening_level(60)
    for observed in (60, 30):
        assert await coord.observe_source_volume(Source.SPOTIFY, observed) is False
        assert coord.get_listening_level() == 60

    later = time.monotonic() + ECHO_WINDOW_SEC + 1.0
    monkeypatch.setattr(time, "monotonic", lambda: later)
    await coord.observe_source_volume(Source.SPOTIFY, 40)
    assert coord.get_listening_level() == 40
    _assert_persisted(persistence, level=40)
    # A reading is never sent back out.
    assert pushes.spotify == [60]


@pytest.mark.parametrize(("door", "live", "recorded", "level", "after"), [
    ("push", -25.0, -25.0, 50, 50),
    ("observe", -25.0, -25.0, 50, 100),
    ("observe", -25.0, -25.0, 100, 100),
    # The record says the guard is gone, but Camilla still attenuates.
    ("observe", -13.0, 0.0, 90, 90),
])
async def test_a_working_spotify_volume_ends_the_guard(make, door, live, recorded, level, after):
    published = []

    async def publish(context):
        published.append(context.downstream_db)

    coord, cam, persistence = make(active=SPOTIFY, db=live, level=level, volume_context_publisher=publish)
    persistence.save_now(recorded)
    if door == "push":
        await coord.set_listening_level(after)
    else:
        await coord.observe_source_volume(Source.SPOTIFY, after)
    assert cam.set_calls[-1] == pytest.approx(0.0)
    assert coord.get_listening_level() == after
    _assert_persisted(persistence, level=after, db=0.0)
    if door == "observe":
        assert published == [pytest.approx(0.0)]
        await coord.observe_source_volume(Source.SPOTIFY, after)
        assert len(published) == 1


async def test_observe_respects_recent_cross_process_write(make):
    """A knob goes to jasper-control, whose outbound stamp this process never sees."""
    coord, _, persistence = make(active=SPOTIFY, level=70)
    persistence.save_listening_level(80)
    assert await coord.observe_source_volume(Source.SPOTIFY, 70) is False
    assert coord.get_listening_level() == 80
    _assert_persisted(persistence, level=80)


async def test_observe_revalidates_active_source_at_mutation_boundary(make):
    """A queued observation cannot land after mux has switched lanes."""
    backend = _FakeBackend(active=SPOTIFY)
    coord, _, _ = make(backend=backend, level=60)
    selections = iter([Source.SPOTIFY.value, Source.BLUETOOTH.value])

    async def changing_selection():
        return next(selections)

    backend.selected_source = changing_selection
    assert await coord.observe_source_volume(Source.SPOTIFY, 40) is False
    assert coord.get_volume_state().effective_percent == 60


@pytest.mark.parametrize(("initial", "accepted"), [(False, True), (True, False)])
async def test_observe_airplay_while_muted_turns_on_initial(make, initial, accepted):
    """`observation_initial` is the whole session-start guard (ADR-0206)."""
    coord, _, _ = make(active=AIRPLAY, level=70)
    await coord.set_muted(True)
    assert await coord.observe_source_volume(Source.AIRPLAY, 40, initial=initial) is accepted
    state = coord.get_volume_state()
    assert (state.listening_level, state.pre_mute_level) == ((40, None) if accepted else (70, 70))


# --- boot and the record on disk ------------------------------------------------------------------


async def test_a_restart_keeps_the_time_of_the_last_change_by_a_person(make):
    """Else each restart starts the idle-reset clock again, and yesterday's 90% stays."""
    coord, _, persistence = make()
    assert (await coord.initialize())[0] == 50
    _assert_persisted(persistence, level=50)

    persistence.path.write_text(json.dumps({
        "version": 2, "main_volume_db": -25.0, "listening_level": 90, "last_used_at": "2026-01-01T00:00:00Z",
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
    await coord.initialize()
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert abs((persistence.load().last_used_at - old).total_seconds()) < 1.0

    await coord.set_listening_level(45)
    assert 0 <= (datetime.now(timezone.utc) - persistence.load().last_used_at).total_seconds() < 5


async def test_a_record_that_becomes_unreadable_does_not_reset_the_level(make):
    coord, cam, persistence = make(level=10)
    coord.load_persisted_level()
    persistence.path.write_bytes(b"\xff")
    assert await coord.adjust_listening_level(5) == 15
    assert cam._db == _db(15)


@pytest.mark.parametrize("refusal", [errno.EROFS, errno.ENOSPC], ids=errno.errorcode.get)
async def test_the_speaker_obeys_while_the_card_takes_no_record(tmp_path, monkeypatch, refusal):
    """The 1 Hz tick writes the recorded level back to Camilla, so a record that is lost undoes the command."""
    ram = tmp_path / "ram"
    monkeypatch.setattr(VolumePersistence, "SPARE_DIR", ram)
    mux, cam, record = _real_coord(tmp_path / "card", handoff_settle_sec=0.0)
    await mux.set_listening_level(60)
    card_refuses = True
    real_open = os.open

    def card_open(path, flags, *args, **kwargs):
        on_card = card_refuses and str(path).startswith(str(record.path.parent))
        creates = flags & os.O_CREAT and on_card and not os.path.exists(path)
        if creates or (on_card and refusal == errno.EROFS and flags & (os.O_RDWR | os.O_WRONLY)):
            raise OSError(refusal, "refused", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", card_open)

    async def command(name: str, *args) -> None:
        # jasper-control builds a coordinator for each request.
        control = VolumeCoordinator(camilla=cam, persistence=VolumePersistence(str(record.path)), backend=_FakeBackend())
        control.load_persisted_level()
        await getattr(control, name)(*args)
        await mux.maybe_reconcile_camilla()

    for name, args, level in [
        ("set_listening_level", (20,), 20), ("adjust_listening_level", (-5,), 15), ("mute", (), 0),
        ("unmute", (), 15), ("set_listening_level", (70,), 70), ("mute", (), 0),
    ]:
        await command(name, *args)
        assert (cam._db, cam.muted) == (_db(level), level == 0), name
    async with mux.source_handoff_operation():
        handoff = await mux.prepare_source_handoff(Source.IDLE, Source.AIRPLAY, reason="test")
        assert handoff.ok and await mux.finalize_source_handoff(handoff)
    assert list(ram.iterdir()) and json.loads(record.path.read_text())["listening_level"] == 60

    card_refuses = False
    await command("set_listening_level", 30)
    assert cam._db == _db(30) and not cam.muted
    assert not list(ram.iterdir()) and json.loads(record.path.read_text())["listening_level"] == 30


@pytest.mark.parametrize("hold_state", ["free", "held", "unreadable"])
@pytest.mark.parametrize(("active", "source"), [({}, Source.IDLE), (SPOTIFY, Source.SPOTIFY)], ids=["camilla", "push"])
async def test_a_boot_restore_writes_no_fader_while_a_measurement_holds_it(
    make, monkeypatch, caplog, measurement_hold_served, hold_state, active, source,
):
    """An unreadable hold waits too (ADR-0368)."""
    caplog.set_level(logging.INFO, logger="jasper")
    coord, cam, persistence = make(active=active, db=-40.0, level=70, mark_user_change=True)
    if hold_state != "free":
        measurement_hold_served.acquire("crossover_v2")
    if hold_state == "unreadable":
        monkeypatch.setattr("jasper.platform.control_client.get_measurement", MagicMock(side_effect=ControlError("refused")))

    target, _reason = await coord.initialize()

    deferred = hold_state != "free"
    assert (cam.events == []) is deferred
    assert [(fields["reason"], fields["hold"], fields["source"])
            for fields in event_field_maps(caplog, "volume.boot_restore_deferred")
            ] == ([("measurement_hold", hold_state, source.value)] if deferred else [])
    _assert_persisted(persistence, level=target)


@pytest.mark.parametrize(("fields", "state"), [
    (None, VolumeState(50)),
    ({}, VolumeState(50)),
    ({"listening_level": 30}, VolumeState(30)),
    ({"listening_level": 30, "pre_mute_level": 30, "mute_token": "m"}, VolumeState(30, 30, "m")),
], ids=["no-record", "no-level", "level", "muted"])
def test_a_record_projects_one_state_for_every_reader(make, fields, state):
    """GET /volume and /state read through `from_record`; the coordinator runs the level they report."""
    coord, _, persistence = make()
    if fields is not None:
        persistence.path.write_text(json.dumps({"main_volume_db": 0.0, **fields}))
    assert VolumeState.from_record(persistence.load()) == state
    assert coord.get_volume_state() == state


# --- a measurement holds the level -----------------------------------------------------------------


async def test_a_measurement_claim_outranks_a_household_volume_set(make):
    coord, cam, _ = make(db=percent_to_db(40), level=40)
    await coord.set_listening_level(40)
    claim = await coord.volume_owner.acquire_level(ClaimKind.SESSION_MEASUREMENT, -12.5)
    assert cam._db == pytest.approx(-12.5)
    cam.set_calls.clear()

    await coord.set_listening_level(70)
    assert (cam.set_calls, cam._db, coord.get_listening_level()) == ([], pytest.approx(-12.5), 70)

    await coord.volume_owner.release(claim)
    assert cam._db == _db(70)


@pytest.mark.parametrize(("door", "muted", "lands"), [
    (lambda coord: coord.set_listening_level(95), False, False),
    (lambda coord: coord.set_listening_level(25), False, False),
    (lambda coord: coord.adjust_listening_level(35), False, False),
    (lambda coord: coord.adjust_listening_level(-35), False, False),
    # Unmute puts the household level back on the fader.
    (lambda coord: coord.unmute(), True, False),
    (lambda coord: coord.set_muted(False), True, False),
    (lambda coord: coord.toggle_mute(), True, False),
    # A person who reaches for silence during a sweep gets it.
    (lambda coord: coord.mute(), False, True),
    (lambda coord: coord.set_muted(True), False, True),
    (lambda coord: coord.toggle_mute(), False, True),
], ids=["up", "down", "adjust-up", "adjust-down", "unmute", "muted-false", "toggle-off", "mute", "muted-true", "toggle-on"])
async def test_only_a_mute_lands_while_measuring(make, door, muted, lands):
    """The voice tools reach these in process, never through jasper-control."""
    coord, cam, persistence = make(level=60)
    if muted:
        await coord.mute()
    await coord.note_measurement_active(True)
    cam.events.clear()
    if lands:
        await door(coord)
        assert cam.muted is True
    else:
        with pytest.raises(VolumeClaimRefused):
            await door(coord)
        assert cam.events == []
        _assert_persisted(persistence, level=60)
    assert coord.is_muted() is (muted or lands)


@pytest.mark.parametrize("source", [Source.USBSINK, Source.SPOTIFY])
@pytest.mark.parametrize("observed", [0, 40])
async def test_a_reading_while_measuring_only_mutes(make, source, observed):
    coord, cam, _ = make(selected=source.value, level=60, db=-20.0)
    await coord.note_measurement_active(True)
    assert await coord.observe_source_volume(source, observed) is (observed == 0)
    if observed == 0:
        assert cam.muted is True
    else:
        assert (cam.set_calls, coord.get_listening_level()) == ([], 60)


async def test_a_stranded_measurement_flag_lapses_at_the_autoclear(make, monkeypatch, caplog):
    """The voice rollback path can drop note_measurement_active(False)."""
    now = [0.0]
    monkeypatch.setattr(voice_measurement, "measurement_monotonic", lambda: now[0])
    coord, _, _ = make(level=70, mark_user_change=True)
    # Each stranded window announces its own lapse, once.
    for level in (20, 30):
        await coord.note_measurement_active(True)
        now[0] += MEASUREMENT_AUTOCLEAR_SEC - 1.0
        with pytest.raises(VolumeClaimRefused):
            await coord.set_listening_level(level)
        now[0] += 1.0
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="jasper"):
            assert await coord.set_listening_level(level) == level
            assert await coord.adjust_listening_level(-5) == level - 5
        assert event_fields(caplog, "volume.measurement_flag_expired")


# --- the level a duck or a graph change gives back -----------------------------------------------------


@pytest.mark.parametrize(("active", "level", "muted", "recorded_db", "expected"), [
    ({}, 70, False, 0.0, percent_to_db(70)),
    ({}, 70, True, 0.0, FLOOR_DB),
    (AIRPLAY, 40, False, 0.0, percent_to_db(40)),
    (SPOTIFY, 70, False, 0.0, 0.0),
    (SPOTIFY, 0, False, 0.0, FLOOR_DB),
    # The guard of a push that failed is intentional and stays.
    (SPOTIFY, 70, False, -1.01, -1.01),
], ids=["idle", "muted", "airplay", "push", "push-at-zero", "guard"])
async def test_the_restore_target_follows_the_carrier_and_the_record(make, active, level, muted, recorded_db, expected):
    coord, cam, persistence = make(active=active, level=38)
    # Another process writes the record.
    persistence.save_listening_level(level)
    persistence.save_now(recorded_db)
    if muted:
        persistence.save_mute_state(level, "remote-mute")
    cam.unavailable = True

    assert await coord.get_camilla_target_db() == pytest.approx(expected)
    assert (await coord.effective_volume_context()).downstream_db == pytest.approx(expected)
    assert coord.get_listening_level() == level


@pytest.fixture
def process(tmp_path, monkeypatch) -> VolumePersistence:
    """The environment that a process builds its own coordinator from."""
    persistence = VolumePersistence(str(tmp_path / "speaker_volume.json"))
    monkeypatch.setenv("JASPER_VOLUME_STATE_PATH", str(persistence.path))
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    monkeypatch.setattr(camilla, "primary_controller", _FakeCamilla)
    monkeypatch.setattr("jasper.volume.volume_coordinator.RendererClient", lambda **_: _FakeBackend(active=AIRPLAY))
    return persistence


async def test_env_target_and_registered_provider_read_current_persisted_intent(process):
    volume_process.install_env_canonical_target_provider()
    for level in (35, 71):
        process.save_listening_level(level)
        assert await volume_process.env_canonical_target_db() == _db(level)
        assert await camilla._canonical_target_db_provider() == _db(level)


async def _no_op(_coord) -> None:
    return None


@pytest.mark.parametrize("build", [
    lambda: with_coordinator(_no_op, camilla_host="127.0.0.1", camilla_port=1234),
    lambda: sound_profile_apply._reconcile_volume_curve_after_settings(camilla_factory=camilla.primary_controller),
    lambda: volume_process.env_canonical_target_db(),
], ids=["jasper-control", "sound-settings", "canonical-target"])
async def test_short_lived_coordinators_take_the_registered_owner(build, process, monkeypatch):
    """One owner per process; before the process registers it, a coordinator builds its own."""
    built: list[VolumeCoordinator] = []

    def recording(**kwargs) -> VolumeCoordinator:
        built.append(VolumeCoordinator(**kwargs))
        return built[-1]

    monkeypatch.setattr("jasper.volume.volume_coordinator.VolumeCoordinator", recording)
    await build()
    volume_process.install_env_canonical_target_provider()
    await build()

    own, shared = (coord.volume_owner for coord in built)
    assert shared is volume_owner()
    assert isinstance(own, VolumeOwner) and own is not shared


async def test_duck_release_never_lands_above_a_volume_change_made_inside_it(tmp_path, monkeypatch):
    """A relative release would give 40 dB back on top of the level that the person just chose."""
    monkeypatch.setattr(camilla, "MAIN_VOLUME_RAMP_SETTLE_S", 0.0)
    coord, cam, client = _owned_coord(tmp_path, db=percent_to_db(70))
    await coord.set_listening_level(70)
    monkeypatch.setattr(camilla, "_canonical_target_db_provider", coord.get_camilla_target_db)
    async with cam._graph_mutation("test.swap"):
        await coord.set_listening_level(30)
    assert client.db == _db(30)
