# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import random
from types import SimpleNamespace

import pytest

from jasper.local_sources.source_events import bluetooth_volume_from_signal
from jasper.camilla.client import CamillaUnavailable
from jasper.camilla.volume_floor import RECONCILE_DRIFT_DB
from jasper.volume import volume_observers as observer_mod
from jasper.local_sources.music_sources import Source
from jasper.volume.volume_curve import percent_to_db
from jasper.volume.volume_observers import VolumeObserver
from jasper.volume.volume_scales import bt_volume_to_listening_level

from tests._async_wait import wait_signalled
from tests._librespot_state import write_librespot_state
from tests._log_events import event_field_maps
from tests.volume_coordinator_fixtures import _FakeBackend, _coord


@pytest.fixture(autouse=True)
def fader_hold(monkeypatch):
    state = {"hold": None}

    async def read():
        return state["hold"]

    monkeypatch.setattr(observer_mod, "read_fader_hold", read)
    return state


@pytest.fixture(autouse=True)
def bluez(monkeypatch):
    """BlueZ's own copy of the phone's volume, and how often it was read."""
    state = SimpleNamespace(volume=None, reads=0, during_read=None)

    async def read():
        state.reads += 1
        if state.during_read is not None:
            state.during_read()
        return state.volume

    monkeypatch.setattr(observer_mod, "a2dp_sink_volume", read)
    return state


class _FakeCoordinator:
    def __init__(self, active: Source = Source.AIRPLAY) -> None:
        self.active = active
        self.observed: list[tuple[Source, float]] = []
        self.reconcile_calls: int = 0
        self.reconcile_sources: list[Source | None] = []
        self.observation_revision: str | None = None
        self.accept_observations = True
        self.observed_once = asyncio.Event()

    async def active_source(self):
        return self.active

    def source_observation_revision(self, source):
        return self.observation_revision

    async def observe_source_volume(self, source, value, *, move=None):
        self.observed.append((source, float(value)))
        self.observed_once.set()
        return self.accept_observations

    async def maybe_reconcile_camilla(self, source: Source | None = None) -> None:
        self.reconcile_calls += 1
        self.reconcile_sources.append(source)


# ---------- Spotify reader -------------------------------------------------


async def test_read_spotify_percent_maps_raw_to_pct(tmp_path):
    """librespot reports volume as raw 0-65535 (16-bit) in the state
    file written by --onevent. Observer maps to 0-100 percent."""
    state = write_librespot_state(
        tmp_path / "librespot.state.env", volume=32768,  # ~50%
    )
    obs = VolumeObserver(
        _FakeCoordinator(),
        librespot_state_path=str(state),
    )
    pct = await obs._read_spotify_percent()
    # 32768/65535 ≈ 0.5000076... → 50% rounded
    assert pct == 50


async def test_read_spotify_percent_handles_missing_state_file(tmp_path, caplog):
    """No state file (librespot hasn't fired any event yet) → None.
    Expected until first Spotify play, and polled at 1 Hz — must not log."""
    obs = VolumeObserver(
        _FakeCoordinator(),
        librespot_state_path=str(tmp_path / "missing.env"),
    )
    with caplog.at_level("DEBUG", logger="jasper.librespot_state"):
        assert await obs._read_spotify_percent() is None
    assert caplog.records == []


async def test_read_spotify_percent_handles_missing_volume_key(tmp_path):
    """State file present but no volume key (e.g. only track_id was
    captured) → None."""
    state = write_librespot_state(
        tmp_path / "librespot.state.env", track_id="spotify:track:X",
    )
    obs = VolumeObserver(
        _FakeCoordinator(),
        librespot_state_path=str(state),
    )
    assert await obs._read_spotify_percent() is None


# ---------- Bluetooth phone volume ----------------------------------------


_PHONE_PCM = "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsnk/source"
_OTHER_PCM = "/org/bluealsa/hci0/dev_11_22_33_44_55_66/a2dpsnk/source"


async def _phone_signals(obs, pcm, volume):
    """One bluealsa D-Bus signal through its reader, then one tick."""
    if volume is None:
        note = bluetooth_volume_from_signal(
            interface="org.freedesktop.DBus.ObjectManager",
            member="InterfacesAdded",
            path="/org/bluealsa",
            body=[pcm, {"org.bluealsa.PCM1": {}}],
        )
    else:
        note = bluetooth_volume_from_signal(
            interface="org.freedesktop.DBus.Properties",
            member="PropertiesChanged",
            path=pcm,
            body=[
                "org.bluealsa.PCM1",
                {"Volume": SimpleNamespace(value=volume << 8 | volume)},
                [],
            ],
        )
    assert note is not None
    obs.note_bluetooth_volume(*note)
    await obs._tick()


async def test_a_phone_that_connects_never_makes_the_speaker_louder(tmp_path):
    """A hearing pin: a phone sends its own level with no touch. See ADR-0503."""
    backend = _FakeBackend(active={"btactive": True})
    coord, cam, _ = _coord(tmp_path, backend=backend, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    for pcm, volume, level in [
        (_PHONE_PCM, None, 30),
        (_PHONE_PCM, 127, 30),  # the phone's own 100 %
        (_PHONE_PCM, None, 30),  # the same phone connects again
        (_PHONE_PCM, 127, 30),
        (_OTHER_PCM, 100, 30),  # and a second phone, with no signal between
        (_OTHER_PCM, None, 30),
        (_OTHER_PCM, 25, 20),  # a phone below the speaker's level
    ]:
        await _phone_signals(obs, pcm, volume)
        assert (volume, coord.get_listening_level()) == (volume, level)
        assert cam._db == pytest.approx(percent_to_db(level))

    # A slider moved while Bluetooth was not playing is not a move.
    backend._active = {}
    await obs._tick()
    await _phone_signals(obs, _OTHER_PCM, 100)
    backend._active = {"btactive": True}
    await obs._tick()
    assert coord.get_listening_level() == 20


@pytest.mark.parametrize(
    ("level", "volumes", "expected"),
    [
        pytest.param(30, (127, 119), 24, id="one_press_down"),
        pytest.param(30, (127, 119, 127), 30, id="down_and_up_again"),
        pytest.param(60, (38, 46), 66, id="speaker_above_the_phone"),
        pytest.param(60, (63, 64), 60, id="less_than_one_point"),
        pytest.param(98, (38, 46), 100, id="stops_at_the_top"),
        pytest.param(30, (127, 64), 1, id="stops_at_the_floor"),
        pytest.param(30, (127, 64, 76), 11, id="up_from_the_floor"),
        pytest.param(30, (127, 0), 0, id="only_a_phone_at_zero_mutes"),
        pytest.param(30, (127, 0, 8), 6, id="up_from_zero"),
        pytest.param(30, (127, 0, 127), 30, id="muted_and_unmuted_with_one_tap"),
        pytest.param(30, (127, 8, 127), 30, id="to_the_floor_and_back_in_one_move"),
        pytest.param(1, (127, 0, 127), 1, id="muted_and_unmuted_at_the_floor"),
        pytest.param(0, (127, 0, 127), 0, id="muted_and_unmuted_at_zero"),
        pytest.param(1, (127, 8, 127), 20, id="down_and_up_at_the_floor_in_one_move"),
        pytest.param(1, (127, 119, 127), 7, id="one_press_up_at_the_floor"),
        pytest.param(0, (127, 119), 0, id="a_press_down_does_not_unmute"),
    ],
)
async def test_a_phone_moves_the_speaker_by_its_own_move(
    tmp_path, level, volumes, expected,
):
    """See ADR-0503."""
    coord, cam, _ = _coord(tmp_path, active={"btactive": True}, level=100)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    await _phone_signals(obs, _PHONE_PCM, volumes[0])
    await coord.set_listening_level(level)

    for volume in volumes[1:]:
        await _phone_signals(obs, _PHONE_PCM, volume)

    assert coord.get_listening_level() == expected
    assert cam._db == pytest.approx(percent_to_db(expected))
    assert cam.muted is (expected == 0)


@pytest.mark.parametrize(("level", "muted"), [(1, False), (40, False), (40, True)])
async def test_a_level_set_while_the_phone_is_at_zero_limits_its_move_up(
    tmp_path, level, muted,
):
    """A hearing pin. See ADR-0503."""
    coord, _, _ = _coord(tmp_path, active={"btactive": True}, level=80)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    for volume in (127, 0):
        await _phone_signals(obs, _PHONE_PCM, volume)
    await coord.set_listening_level(level)
    await coord.set_muted(muted)
    await _phone_signals(obs, _PHONE_PCM, 127)
    assert coord.get_listening_level() == level


async def test_no_sequence_of_readings_adds_more_than_the_phone_moved_up(
    tmp_path, bluez,
):
    """A hearing pin. See ADR-0503."""
    rng = random.Random(503)
    backend = _FakeBackend(active={"btactive": True})
    coord, cam, _ = _coord(
        tmp_path, backend=backend, level=30, db=percent_to_db(30),
    )
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    pcm = _PHONE_PCM
    last: int | None = None
    above_floor = before_move = 30
    trail: list[tuple[str, int | None]] = []

    for _ in range(300):
        if coord.get_listening_level() > 1:
            above_floor = coord.get_listening_level()
        event = rng.choice(
            ["move"] * 6 + ["connect", "other", "resume", "set", "mute", "unmute"]
        )
        if event == "set":
            await coord.set_listening_level(rng.choice([0, 1, rng.randrange(101)]))
            continue
        if event in ("mute", "unmute"):
            await coord.set_muted(event == "mute")
            continue
        before = coord.get_volume_state()
        volume: int | None = rng.choice([0, rng.randrange(128), rng.randrange(128)])
        moved_up = 0
        limit = above_floor if last == 0 or before.listening_level <= 1 else 100
        if last == 0:
            set_since = before.listening_level and not before.muted
            limit = before.listening_level if set_since else min(
                limit, max(before.listening_level, before_move),
            )
        if event != "move" or last != 0:  # a phone that repeats its 0 did not move
            known = before.listening_level or (event == "move" and last)
            before_move = before.listening_level if known else 100
        if event == "move" and last is not None:
            if rng.random() < 0.5:
                volume = max(0, min(127, last + rng.choice([-8, -1, 1, 8])))
            moved_up = max(0, (
                bt_volume_to_listening_level(volume)
                - bt_volume_to_listening_level(last)
            ))
        elif event == "connect":
            volume, bluez.volume = None, rng.choice([None, volume])
        elif event == "other":
            pcm = _OTHER_PCM if pcm == _PHONE_PCM else _PHONE_PCM
        elif event == "resume":
            backend._active = {}
            await _phone_signals(obs, pcm, volume)
            backend._active = {"btactive": True}
        last = volume
        trail.append((event, volume))
        await _phone_signals(obs, pcm, volume)

        after = coord.get_volume_state()
        assert after.listening_level <= before.listening_level + moved_up, trail
        assert after.listening_level <= limit, trail
        if not moved_up:
            assert after.effective_percent <= before.effective_percent, trail
        fader = pytest.approx(
            percent_to_db(after.effective_percent), abs=RECONCILE_DRIFT_DB,
        )
        assert cam._db == fader, trail
        assert cam.muted is after.muted, trail


async def test_a_phone_unmuted_after_a_restart_of_mux_stays_low(tmp_path):
    """The level from before the phone's 0 % is not known then. See ADR-0503."""
    coord, _, _ = _coord(tmp_path, active={"btactive": True}, level=0)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    for volume in (0, 127):
        await _phone_signals(obs, _PHONE_PCM, volume)
    assert coord.get_listening_level() == 20


async def test_a_reading_that_fails_half_way_does_not_add_its_move_again(tmp_path):
    """A hearing pin. See ADR-0503."""
    coord, cam, _ = _coord(tmp_path, active={"btactive": True}, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    await _phone_signals(obs, _PHONE_PCM, 64)
    cam.write_errors = [CamillaUnavailable("test")] * 2

    with pytest.raises(CamillaUnavailable):
        await _phone_signals(obs, _PHONE_PCM, 72)
    for _ in range(4):
        with contextlib.suppress(CamillaUnavailable):
            await obs._tick()

    assert coord.get_listening_level() == 37


async def test_a_phone_that_comes_back_at_its_old_level_is_read_once(
    tmp_path, bluez,
):
    """bluealsa sends no volume signal then. See ADR-0503."""
    coord, _, _ = _coord(tmp_path, active={"btactive": True}, level=90)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    bluez.volume = 25

    await _phone_signals(obs, _PHONE_PCM, None)
    await obs._tick()
    assert (coord.get_listening_level(), bluez.reads) == (20, 1)

    # The phone's own level may still follow, with no touch.
    await _phone_signals(obs, _PHONE_PCM, 127)
    assert (coord.get_listening_level(), bluez.reads) == (20, 1)

    await _phone_signals(obs, _PHONE_PCM, None)
    assert bluez.reads == 2


async def test_a_signal_that_lands_during_the_read_is_a_first_reading(
    tmp_path, bluez,
):
    coord, _, _ = _coord(tmp_path, active={"btactive": True}, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    bluez.volume = 25
    bluez.during_read = lambda: obs.note_bluetooth_volume(_PHONE_PCM, 127)

    await obs._tick()
    await obs._tick()
    assert coord.get_listening_level() == 30


async def test_a_phone_that_connects_does_not_end_a_mute(tmp_path):
    coord, cam, _ = _coord(tmp_path, active={"btactive": True}, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    await coord.mute()

    # Nor does a move down. The level that the mute restores follows the phone.
    for volume, restore in [(127, 30), (119, 24), (0, 1)]:
        await _phone_signals(obs, _PHONE_PCM, volume)
        assert cam.muted is True
        assert coord.get_volume_state().restore_percent == restore

    await _phone_signals(obs, _PHONE_PCM, 8)
    assert cam.muted is False
    assert coord.get_listening_level() == 7


# ---------- _maybe_observe filtering --------------------------------------


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        # First observation per source propagates — the source's reality on
        # first contact is what listening_level should reflect.
        ((40.0,), [40.0]),
        ((40.0, 40.2), [40.0]),          # < 0.5 unit drift is polling churn
        ((40.0, 45.0), [40.0, 45.0]),
    ],
)
async def test_maybe_observe_propagates_only_real_change(values, expected):
    coord = _FakeCoordinator()
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    for value in values:
        await obs._maybe_observe(Source.SPOTIFY, value)

    assert coord.observed == [(Source.SPOTIFY, v) for v in expected]


async def test_maybe_observe_same_zero_again_for_new_mute_revision():
    """A second mute token must cross the observer even if Spotify stayed 0."""
    coord = _FakeCoordinator()
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    coord.observation_revision = "mute-a"
    await obs._maybe_observe(Source.SPOTIFY, 0.0)
    coord.observation_revision = "mute-b"
    await obs._maybe_observe(Source.SPOTIFY, 0.0)

    assert coord.observed == [
        (Source.SPOTIFY, 0.0),
        (Source.SPOTIFY, 0.0),
    ]


async def test_maybe_observe_retries_declined_unchanged_value():
    """Declined policy input is not cached as if it became canonical truth."""
    coord = _FakeCoordinator()
    coord.accept_observations = False
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    await obs._maybe_observe(Source.SPOTIFY, 65.0)
    await obs._maybe_observe(Source.SPOTIFY, 65.0)

    assert coord.observed == [
        (Source.SPOTIFY, 65.0),
        (Source.SPOTIFY, 65.0),
    ]


@pytest.mark.parametrize(
    ("hold", "value", "forwarded"),
    [
        pytest.param("held", 40.0, False, id="held_level_waits"),
        pytest.param("held", 0.0, True, id="held_mute_lands"),
        pytest.param("unreadable", 40.0, True, id="unreadable_lands"),
    ],
)
async def test_a_held_fader_holds_back_a_nonzero_reading(
    fader_hold, hold, value, forwarded,
):
    """jasper-mux gets no MEASURE_PAUSE, so the hold stands in for it: a
    non-zero reading waits, uncached, while a measurement holds the fader
    (ADR-0455)."""
    fader_hold["hold"] = hold
    coord = _FakeCoordinator()
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    await obs._maybe_observe(Source.SPOTIFY, value)
    assert coord.observed == ([(Source.SPOTIFY, value)] if forwarded else [])

    fader_hold["hold"] = None
    await obs._maybe_observe(Source.SPOTIFY, value)
    assert coord.observed == [(Source.SPOTIFY, value)]


# ---------- full tick -------------------------------------------------------


@pytest.mark.parametrize(
    ("active", "expected_observed"),
    [
        (Source.IDLE, []),
        (Source.USBSINK, []),
        (Source.AIRPLAY, []),
        (Source.SPOTIFY, [(Source.SPOTIFY, 100.0)]),
        (Source.BLUETOOTH, [(Source.BLUETOOTH, 64.0)]),
    ],
)
async def test_tick_observes_only_the_active_source(
    active, expected_observed, tmp_path,
):
    """See ADR-0206."""
    coord = _FakeCoordinator(active=active)
    state = write_librespot_state(
        tmp_path / "librespot.state.env", volume=65535,  # 100%
    )
    obs = VolumeObserver(coord, librespot_state_path=str(state))
    obs.note_bluetooth_volume(_PHONE_PCM, 64)

    await obs._tick()

    assert coord.observed == expected_observed


async def test_a_bluetooth_volume_does_not_wait_for_the_poll():
    coord = _FakeCoordinator(active=Source.BLUETOOTH)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    obs.POLL_INTERVAL_SEC, obs.WAKE_SPACING_SEC = 3600.0, 0.0
    await obs.start()
    try:
        while not coord.reconcile_calls:  # the first tick, before any volume
            await asyncio.sleep(0)
        obs.note_bluetooth_volume(_PHONE_PCM, 64)
        await wait_signalled(coord.observed_once, "the phone's volume observed")
    finally:
        await obs.stop()

    assert coord.observed == [(Source.BLUETOOTH, 64.0)]


async def test_tick_forwards_same_value_on_source_activation(tmp_path):
    """Reactivating Spotify at the same cached percent must still reach
    the coordinator so a degraded push guard can be cleared."""
    coord = _FakeCoordinator(active=Source.SPOTIFY)
    state = write_librespot_state(
        tmp_path / "librespot.state.env", volume=65535,  # 100%
    )
    obs = VolumeObserver(coord, librespot_state_path=str(state))
    obs._last_active_source = Source.AIRPLAY
    obs._last_seen[Source.SPOTIFY] = 100.0

    await obs._tick()

    assert coord.observed == [(Source.SPOTIFY, 100.0)]


async def test_tick_calls_reconciler_every_tick(tmp_path):
    """Self-healing convergence runs on every tick."""
    coord = _FakeCoordinator(active=Source.IDLE)
    obs = VolumeObserver(
        coord,
        librespot_state_path=str(tmp_path / "missing.env"),
    )


    await obs._tick()
    await obs._tick()
    await obs._tick()
    assert coord.reconcile_calls == 3
    assert coord.reconcile_sources == [Source.IDLE, Source.IDLE, Source.IDLE]


async def test_tick_continues_when_reconciler_raises(tmp_path, caplog):
    """The reconciler is supposed to swallow internally, but if a
    future bug makes it raise the observer must keep running —
    observation is the more important responsibility."""
    import logging

    class _BrokenCoord(_FakeCoordinator):
        async def maybe_reconcile_camilla(self, source: Source | None = None) -> None:
            raise RuntimeError("simulated reconciler bug")

    coord = _BrokenCoord(active=Source.IDLE)
    obs = VolumeObserver(
        coord,
        librespot_state_path=str(tmp_path / "missing.env"),
    )

    caplog.set_level(logging.WARNING, logger="jasper.volume_observers")
    # Must not raise out of _tick.
    await obs._tick()
    assert any(
        "reconciler raised" in r.message for r in caplog.records
    )


async def test_tick_failure_speaks_on_its_edges_not_every_second(
    tmp_path, caplog,
):
    """A daemon that stays down would otherwise be 3,600 WARN lines an hour at
    POLL_INTERVAL_SEC. One line opens the fault, one closes it and says how
    long it held. Delete with the events.
    """
    import logging

    caplog.set_level(logging.INFO, logger="jasper.volume_observers")
    obs = VolumeObserver(
        _FakeCoordinator(), librespot_state_path=str(tmp_path / "missing.env"),
    )
    obs.POLL_INTERVAL_SEC = obs.WAKE_SPACING_SEC = 0.0
    settled = asyncio.Event()
    ticks = 0

    async def flaky_tick() -> None:
        nonlocal ticks
        ticks += 1
        if ticks <= 3:
            raise RuntimeError("busctl vanished")
        if ticks >= 5:
            settled.set()

    obs._tick = flaky_tick
    task = asyncio.create_task(obs._run())
    try:
        await wait_signalled(settled, "observer recovered", producer=task)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    (failed,) = event_field_maps(caplog, "volume.observer_tick_failed")
    assert failed["error"] == "RuntimeError: busctl vanished"
    (recovered,) = event_field_maps(caplog, "volume.observer_tick_recovered")
    assert recovered["consecutive_failures"] == "3"
