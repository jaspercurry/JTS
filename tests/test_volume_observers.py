# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import random
from types import SimpleNamespace

import pytest

from jasper.active_speaker import session_volume_plan
from jasper.local_sources.source_events import bluetooth_volume_from_signal
from jasper.camilla.client import CamillaUnavailable
from jasper.camilla.volume_floor import RECONCILE_DRIFT_DB
from jasper.volume import volume_observers as observer_mod
from jasper.local_sources.music_sources import Source
from jasper.volume.volume_curve import percent_to_db
from jasper.volume.volume_observers import VolumeObserver
from jasper.volume.volume_scales import PhoneScale

from tests._async_wait import wait_signalled
from tests._librespot_state import write_librespot_state
from tests._log_events import event_field_maps
from tests.fake_clock_fixtures import FakeClock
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
        self.initials: list[bool] = []
        self.observed_once = asyncio.Event()

    async def active_source(self):
        return self.active

    def source_observation_revision(self, source):
        return self.observation_revision

    async def observe_source_volume(self, source, value, *, initial=False):
        self.observed.append((source, float(value)))
        self.initials.append(initial)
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
    with caplog.at_level("DEBUG", logger="jasper.local_sources.librespot_state"):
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


def _avrcp(percent: float) -> int:
    return round(percent * 127 / 100)


def test_every_level_comes_back_after_the_phones_mute():
    """The rounding of every pair, in percent. See ADR-0503."""
    for level in range(1, 101):
        for phone in range(1, 101):
            scale = PhoneScale()
            assert [
                scale.apply(phone, level, first=True),
                scale.apply(0, scale.level, first=False),
                scale.apply(phone, scale.level, first=False),
            ] == [min(level, phone), 0, min(level, phone)], (level, phone)
            assert scale.apply(100, scale.level, first=False) <= scale.base + 0.5


async def test_a_phone_that_connects_never_makes_the_speaker_louder(tmp_path, bluez):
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

    # Nor does it end a mute, when BlueZ last saw that phone at 0 %.
    await coord.mute()
    bluez.volume = 0
    for volume in (None, 127):
        await _phone_signals(obs, _PHONE_PCM, volume)
        assert (volume, cam.muted) == (volume, True)


@pytest.mark.parametrize(
    ("level", "steps"),
    [
        pytest.param(
            30, [(100, 30), (94, 28), (50, 15), (100, 30)], id="down_and_up",
        ),
        pytest.param(1, [(100, 1), (0, 0), (100, 1)], id="mute_in_one_tap_at_1"),
        pytest.param(80, [(100, 80), (0, 0), (100, 80)], id="mute_in_one_tap_at_80"),
        pytest.param(
            80, [(100, 80), (50, 40), (0, 0), (50, 40), (100, 80)], id="mute_in_steps",
        ),
        pytest.param(
            80, [(100, 80), ("set", 30), (0, 0), (100, 30)], id="set_before_a_mute",
        ),
        pytest.param(
            80, [(100, 80), (0, 0), ("set", 30), (100, 30)], id="set_during_a_mute",
        ),
        pytest.param(
            80, [(50, 50), ("set", 20), (25, 10), (100, 40)], id="set_at_half_volume",
        ),
        pytest.param(
            30, [(50, 30), ("set", 60), (56, 56), (100, 100)], id="set_above_the_phone",
        ),
        pytest.param(
            30, [(49.7, 30), ("set", 60), (50, 60)], id="less_than_one_percent",
        ),
        pytest.param(
            30, [(100, 30), ("set", 0), (50, 0), (100, 0)], id="set_to_zero",
        ),
        pytest.param(
            30, [(100, 30), (0, 0), ("reconnect", 0), (60, 0), (54, 0), (66, 13), (100, 20)],
            id="a_phone_left_it_at_zero",
        ),
    ],
)
async def test_a_phone_scales_the_level_that_a_person_set(tmp_path, level, steps):
    """See ADR-0503."""
    coord, cam, _ = _coord(tmp_path, active={"btactive": True}, level=level)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    for step, (phone, expected) in enumerate(steps):
        if phone == "set":
            await coord.set_listening_level(expected)
        else:
            await _phone_signals(
                obs, _PHONE_PCM, None if phone == "reconnect" else _avrcp(phone),
            )
        assert (step, coord.get_listening_level()) == (step, expected)
        assert cam._db == pytest.approx(percent_to_db(expected))
        assert cam.muted is (expected == 0)


async def test_no_sequence_of_readings_takes_the_speaker_above_its_base(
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
    phone, given, base = 0, 30, 30.0  # phone: the reading in force, in percent
    copy: int | None = None  # what BlueZ said, until the first signal
    trail: list[tuple[str, int]] = []

    for step in range(400):
        event = rng.choice(
            ["move"] * 6
            + ["tap", "connect", "other", "resume", "set", "mute", "unmute"]
        ) if step else "connect"
        if event == "set":
            await coord.set_listening_level(rng.choice([0, 1, rng.randrange(101)]))
            continue
        if event in ("mute", "unmute"):
            await coord.set_muted(event == "mute")
            continue
        start = coord.get_volume_state().listening_level
        readings = [rng.choice([0, 100, phone, rng.randrange(101), rng.randrange(101)])]
        if event == "tap":
            readings = [0, phone]
        for percent in readings:
            trail.append((event, percent))
            before = coord.get_volume_state()
            first = event in ("connect", "resume") or (
                event == "other" if copy is None else not percent <= copy < 100
            )
            copy = None
            if event == "connect":
                bluez.volume, copy = _avrcp(percent), percent
                await _phone_signals(obs, pcm, None)
            else:
                if event == "other":
                    pcm = _OTHER_PCM if pcm == _PHONE_PCM else _PHONE_PCM
                if event == "resume":
                    backend._active = {}
                    await obs._tick()
                    backend._active = {"btactive": True}
                await _phone_signals(obs, pcm, _avrcp(percent))

            after = coord.get_volume_state()
            if not first and percent == phone:
                assert after == before, trail
            else:
                if first or before.listening_level != given:
                    in_force = percent if first else phone
                    base = min(100.0, before.listening_level * 100 / (in_force or 100))
                    if first and before.listening_level == 0:
                        base = 20
                given = after.listening_level
                assert given <= min(percent, base + 0.5), trail
            if first or percent <= phone:
                assert after.effective_percent <= before.effective_percent, trail
            phone = percent
            assert cam._db == pytest.approx(
                percent_to_db(after.effective_percent), abs=RECONCILE_DRIFT_DB,
            ), trail
            assert cam.muted is after.muted, trail
        if event == "tap" and phone and start:
            assert coord.get_volume_state().listening_level == min(start, phone), trail


async def test_a_reading_that_fails_half_way_is_not_applied_twice(tmp_path):
    coord, cam, _ = _coord(tmp_path, active={"btactive": True}, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    await _phone_signals(obs, _PHONE_PCM, _avrcp(100))
    cam.write_errors = [CamillaUnavailable("test")] * 2

    with pytest.raises(CamillaUnavailable):
        await _phone_signals(obs, _PHONE_PCM, _avrcp(50))
    for _ in range(4):
        with contextlib.suppress(CamillaUnavailable):
            await obs._tick()

    assert coord.get_listening_level() == 15
    assert cam._db == pytest.approx(percent_to_db(15))


@pytest.mark.parametrize(
    ("level", "copy", "after_read", "signals"),
    [
        # The phone's own level may still follow, with no touch.
        pytest.param(90, 20, 20, [(100, 20), (50, 10)], id="signal_above_the_copy"),
        pytest.param(60, 100, 60, [(50, 50), (25, 25)], id="copy_that_can_be_unknown"),
        pytest.param(30, 0, 0, [(50, 0), (100, 20)], id="signal_above_a_copy_of_zero"),
        pytest.param(30, 50, 30, [(25, 15), (50, 30)], id="signal_below_the_copy"),
    ],
)
async def test_a_phone_that_comes_back_at_its_old_level_is_read_once(
    tmp_path, bluez, level, copy, after_read, signals,
):
    """bluealsa sends no volume signal then. See ADR-0503."""
    coord, _, _ = _coord(tmp_path, active={"btactive": True}, level=level)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    bluez.volume = _avrcp(copy)

    await _phone_signals(obs, _PHONE_PCM, None)
    await obs._tick()
    assert (coord.get_listening_level(), bluez.reads) == (after_read, 1)

    for phone, expected in signals:
        await _phone_signals(obs, _PHONE_PCM, _avrcp(phone))
        assert (coord.get_listening_level(), bluez.reads) == (expected, 1)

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


async def test_only_a_move_up_of_the_phone_ends_a_mute(tmp_path):
    """See ADR-0503."""
    coord, cam, _ = _coord(tmp_path, active={"btactive": True}, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")
    await coord.mute()

    # The level that the mute restores follows the phone.
    for phone, restore in [(100, 30), (50, 15), (0, 0)]:
        await _phone_signals(obs, _PHONE_PCM, _avrcp(phone))
        assert cam.muted is True
        assert coord.get_volume_state().restore_percent == restore

    await _phone_signals(obs, _PHONE_PCM, _avrcp(50))
    assert cam.muted is False
    assert coord.get_volume_state().effective_percent == 15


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
    ("source", "hold", "value", "forwarded"),
    [
        pytest.param(Source.SPOTIFY, "held", 40.0, False, id="held_level_waits"),
        pytest.param(Source.SPOTIFY, "held", 0.0, True, id="held_mute_lands"),
        pytest.param(Source.SPOTIFY, "unreadable", 60.0, True, id="unreadable_lands"),
        pytest.param(Source.USBSINK, "held", 40.0, False, id="usb_held_level_waits"),
        pytest.param(Source.USBSINK, "held", 0.0, True, id="usb_held_mute_lands"),
        pytest.param(Source.USBSINK, "unreadable", 40.0, False, id="usb_unreadable_level_waits"),
        pytest.param(Source.USBSINK, "unreadable", 0.0, True, id="usb_unreadable_mute_lands"),
    ],
)
async def test_a_held_fader_holds_back_a_nonzero_reading(
    fader_hold, source, hold, value, forwarded,
):
    """jasper-mux gets no MEASURE_PAUSE, so the hold stands in for it: a
    non-zero reading waits, uncached, while a measurement holds the fader
    (ADR-0455)."""
    fader_hold["hold"] = hold
    coord = _FakeCoordinator()
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    await obs._maybe_observe(source, value)
    assert coord.observed == ([(source, value)] if forwarded else [])

    fader_hold["hold"] = None
    await obs._maybe_observe(source, value)
    assert coord.observed == [(source, value)]


# ---------- the USB host's slider (ADR-0513) --------------------------------


async def test_a_host_move_lands_once_when_usb_becomes_active(tmp_path):
    """A move waits for USB. After it has landed, USB starting again must not
    undo a level that someone set since."""
    backend = _FakeBackend(active={"aplactive": True})
    coord, cam, _ = _coord(tmp_path, backend=backend, level=30)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    obs.note_host_volume(64)
    await obs._tick()
    assert coord.get_volume_state().listening_level == 30

    backend._active = {"usbsinkactive": True}
    await obs._tick()
    assert coord.get_volume_state().listening_level == 64
    assert cam._db == pytest.approx(percent_to_db(64))

    await coord.set_listening_level(20)
    for playing in (False, True):
        backend._active = {"usbsinkactive": playing}
        await obs._tick()
    assert coord.get_volume_state().listening_level == 20

    obs.note_host_volume(64)  # moved, and back where it was
    await obs._tick()
    assert coord.get_volume_state().listening_level == 64


async def test_a_hosts_first_move_ends_a_mute(tmp_path):
    """Only a move comes here, so none of them is a first reading."""
    backend = _FakeBackend(active={"usbsinkactive": True})
    coord, _, _ = _coord(tmp_path, backend=backend, level=30)
    await coord.set_muted(True)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    obs.note_host_volume(40)
    await obs._tick()

    assert coord.get_volume_state().effective_percent == 40


async def test_a_host_move_is_forgotten_after_an_hour(monkeypatch):
    """It must outlive the longest measurement, and no more than that: USB can
    start much later, at a level that someone set in between."""
    assert observer_mod.HOST_MOVE_KEEP_SEC >= session_volume_plan.MAX_WALL_CLOCK_CEILING_S
    clock = FakeClock()
    monkeypatch.setattr(observer_mod.time, "monotonic", clock.monotonic)
    coord = _FakeCoordinator(active=Source.IDLE)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    obs.note_host_volume(64)
    clock.now += observer_mod.HOST_MOVE_KEEP_SEC
    coord.active = Source.USBSINK
    await obs._tick()

    assert coord.observed == []


async def test_a_waiting_host_move_is_forgotten_with_its_mixer():
    """The next mixer can start at any level, so the old move is not where the
    host's slider is when USB starts."""
    coord = _FakeCoordinator(active=Source.AIRPLAY)
    obs = VolumeObserver(coord, librespot_state_path="/nonexistent.env")

    obs.note_host_volume(88)
    await obs._tick()
    obs.note_host_volume(None)
    coord.active = Source.USBSINK
    await obs._tick()

    assert coord.observed == []


# ---------- full tick -------------------------------------------------------


@pytest.mark.parametrize(
    ("active", "expected_observed"),
    [
        (Source.IDLE, []),
        (Source.USBSINK, [(Source.USBSINK, 64.0)]),
        (Source.AIRPLAY, []),
        (Source.SPOTIFY, [(Source.SPOTIFY, 100.0)]),
        (Source.BLUETOOTH, [(Source.BLUETOOTH, 50.0)]),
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
    obs.note_host_volume(64)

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

    assert coord.observed == [(Source.BLUETOOTH, 50.0)]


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

    caplog.set_level(logging.WARNING, logger="jasper.volume.volume_observers")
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

    caplog.set_level(logging.INFO, logger="jasper.volume.volume_observers")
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
