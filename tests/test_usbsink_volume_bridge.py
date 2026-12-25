# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for jasper.volume.volume_bridge.VolumeBridge."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from types import ModuleType
from unittest.mock import patch

import pytest

from jasper.active_speaker import session_volume_plan
from jasper.volume.volume_bridge import (
    MIXER_ELEMENT_NAME,
    POST_RETRY_BACKOFF_FACTOR,
    POST_RETRY_CEILING_SEC,
    POST_RETRY_INTERVAL_SEC,
    POST_RETRY_MAX_SEC,
    VolumeBridge,
    VolumeBridgeUnavailable,
)
from tests._async_wait import settle
from tests._log_events import event_fields
from tests.fake_clock_fixtures import FakeClock

# The kernel reports the UAC2 volume control as a 0-based STEP INDEX: 0..50 for
# our advertised -50..0 dB / 1 dB-step range.
IDX_MIN = 0
IDX_MAX = 50


def _set_range(bridge: VolumeBridge) -> None:
    """Put a bridge into the hardware-real state after the mixer opened."""
    bridge._vol_min = IDX_MIN
    bridge._vol_max = IDX_MAX


# ----------------------------------------------------------------------
# Fake `alsaaudio` binding. The real one is Linux-only and needs a live
# UAC2 gadget card; the shapes below are the ones jts3 reports (see
# test_raw_step_index_matches_pyalsaaudio_normalized_percent).
# ----------------------------------------------------------------------


_UNITS_DB = 2


class _FakeMixer:
    """One simple-mixer element backed by a real pipe, so the bridge's
    `loop.add_reader` on `polldescriptors()` is exercised for real.
    """

    def __init__(self, raw: int = 41, *, playback: int = 80) -> None:
        self._fds: tuple[int, int] | None = None
        self.raw = raw
        self.playback = playback
        self.volumes = ["Playback Volume", "Capture Volume", "Joined Capture Volume"]
        self.switches = ["Playback Mute", "Capture Mute", "Joined Capture Mute"]
        self.rec = [1]
        self.fail: BaseException | None = None
        self.handled = 0
        self.closed = False

    def _pipe(self) -> tuple[int, int]:
        if self._fds is None:
            self._fds = os.pipe()
        return self._fds

    def polldescriptors(self):
        return [(self._pipe()[0], 41)]

    def handleevents(self) -> int:
        self.handled += 1
        os.read(self._pipe()[0], 4096)
        if self.fail is not None:
            raise self.fail
        return 1

    def volumecap(self):
        return list(self.volumes)

    def switchcap(self):
        return list(self.switches)

    def getrange(self, pcmtype=None, units=None):
        # pyalsaaudio 0.11: an unqualified call reads the PLAYBACK half, and dB
        # comes in hundredths.
        if pcmtype is None:
            return [0, 100]
        return [-5000, 0] if units == _UNITS_DB else [IDX_MIN, IDX_MAX]

    def getvolume(self, pcmtype=None, units=None):
        if self.fail is not None:
            raise self.fail
        # Mirrors pyalsaaudio: unqualified getvolume() resolves to the
        # PLAYBACK half whenever the element has one.
        if pcmtype is None:
            return [self.playback]
        return [self.raw]

    def getrec(self):
        return list(self.rec)

    def close(self) -> None:
        self.closed = True
        for fd in self._fds or ():
            os.close(fd)

    # --- test-side driver -------------------------------------------------
    def emit(self, raw: int | None = None) -> None:
        """Make the control FD readable, as a host slider move would."""
        if raw is not None:
            self.raw = raw
        os.write(self._pipe()[1], b"x")


def _fake_alsaaudio(*mixers: _FakeMixer | Exception) -> ModuleType:
    """The binding, handing out one of ``mixers`` for each open; an exception
    in the list is raised instead."""
    module = ModuleType("alsaaudio")
    module.VOLUME_UNITS_RAW = 1  # type: ignore[attr-defined]
    module.VOLUME_UNITS_DB = _UNITS_DB  # type: ignore[attr-defined]
    # Matches real pyalsaaudio 0.11 (SND_PCM_STREAM_{PLAYBACK,CAPTURE}).
    module.PCM_CAPTURE = 1  # type: ignore[attr-defined]
    module.cards = lambda: ["UMIK2", "UAC2Gadget"]  # type: ignore[attr-defined]
    module.card_indexes = lambda: [0, 4]  # type: ignore[attr-defined]
    pending = list(mixers)

    def _mixer(control, cardindex):
        assert control == MIXER_ELEMENT_NAME
        assert cardindex == 4
        mixer = pending.pop(0)
        if isinstance(mixer, Exception):
            raise mixer
        return mixer

    module.Mixer = _mixer  # type: ignore[attr-defined]
    return module


def _bridge_on(*mixers: _FakeMixer | Exception, **kwargs) -> VolumeBridge:
    """A bridge that opens one of ``mixers`` for each `_open_mixer()`."""
    return VolumeBridge(
        card_name="UAC2Gadget", alsaaudio_module=_fake_alsaaudio(*mixers), **kwargs
    )


def _ready_bridge(*mixers: _FakeMixer, **kwargs) -> VolumeBridge:
    """The same, already in the state that opening a mixer leaves."""
    bridge = _bridge_on(*mixers, **kwargs)
    bridge._has_switch = True
    _set_range(bridge)
    return bridge


# ----------------------------------------------------------------------
# _open_mixer(): range, switch, and what makes the card unusable
# ----------------------------------------------------------------------


@pytest.mark.parametrize("switches", [["Playback Mute", "Capture Mute"], ["Playback Mute"]])
def test_open_reads_the_capture_half_of_the_merged_element(caplog, switches):
    caplog.set_level(logging.INFO, logger="jasper.volume.volume_bridge")
    mixer = _FakeMixer()
    mixer.switches = switches
    bridge = _bridge_on(mixer)

    bridge._open_mixer()

    assert (bridge._vol_min, bridge._vol_max) == (IDX_MIN, IDX_MAX)
    assert bridge._has_switch is ("Capture Mute" in switches)
    started = event_fields(caplog, "usbsink.volume_bridge_started")
    assert started["db"] == "-50.0..0.0"


def test_open_refuses_an_element_with_only_a_playback_volume():
    """With the USB mic export on, the element exists even when the gadget
    advertises no capture volume."""
    mixer = _FakeMixer()
    mixer.volumes = ["Playback Volume"]
    with pytest.raises(VolumeBridgeUnavailable):
        _bridge_on(mixer)._open_mixer()


def test_open_refuses_a_card_that_is_not_there():
    bridge = VolumeBridge(card_name="MissingCard", alsaaudio_module=_fake_alsaaudio())
    with pytest.raises(VolumeBridgeUnavailable):
        bridge._open_mixer()


async def test_run_retries_after_a_transient_mixer_miss(monkeypatch):
    mixer = _FakeMixer()
    bridge = _bridge_on(
        OSError("not enumerated yet"), mixer, discovery_retry_interval_sec=0.01
    )

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        return True

    monkeypatch.setattr(bridge, "_post", _accept)
    task = asyncio.create_task(bridge.run())
    try:
        for _ in range(50):
            if bridge._mixer is mixer:
                break
            await asyncio.sleep(0.01)
        assert bridge._mixer is mixer
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_missing_alsa_binding_degrades_to_discovery_retry():
    """A tier whose venv lacks the Linux-only binding must idle on the
    discovery retry loop, not crash-loop the unit under Restart=on-failure."""
    bridge = VolumeBridge(card_name="UAC2Gadget")
    with patch(
        "jasper.volume.volume_bridge._load_alsaaudio",
        side_effect=ImportError("alsaaudio"),
    ):
        with pytest.raises(VolumeBridgeUnavailable):
            bridge._open_mixer()


async def test_mixer_reset_backs_off_before_rediscovery(monkeypatch):
    """A card that enumerates but whose reads always fail must not spin
    discovery: the reset pays the discovery retry interval, like any other
    failure."""
    broken, healthy = _FakeMixer(), _FakeMixer()
    broken.fail = OSError(5, "EIO")
    bridge = _bridge_on(broken, healthy, discovery_retry_interval_sec=7.0)

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def _record_sleep(delay):
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)
    task = asyncio.create_task(bridge.run())
    try:
        for _ in range(200):
            if bridge._mixer is healthy:
                break
            await real_sleep(0)
        assert bridge._mixer is healthy
        # The ONLY sleep between the broken mixer and its replacement.
        assert delays == [7.0]
        assert broken.closed
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_run_reopens_mixer_after_it_breaks(monkeypatch):
    """The gadget function re-enumerating under the process invalidates the
    control FDs. The bridge closes them and opens the mixer again instead of
    exiting the unit."""
    broken = _FakeMixer()
    healthy = _FakeMixer()
    bridge = _bridge_on(broken, healthy, discovery_retry_interval_sec=0.01)

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        return True

    monkeypatch.setattr(bridge, "_post", _accept)
    task = asyncio.create_task(bridge.run())
    try:
        for _ in range(20):
            if bridge._mixer is broken:
                break
            await asyncio.sleep(0.01)
        broken.fail = OSError(9, "Bad file descriptor")
        broken.emit()
        for _ in range(50):
            if bridge._mixer is healthy:
                break
            await asyncio.sleep(0.01)
        assert broken.closed
        assert bridge._mixer is healthy
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# ----------------------------------------------------------------------
# _raw_to_pct() — step-index -> visible macOS slider percent (#1698)
#
# HARDWARE-REAL inputs: the kernel reports a 0-based STEP INDEX (0..50),
# not dB. On the live Mac/UAC2 path, the normalized step fraction is the
# square root of the visible slider fraction, so _raw_to_pct squares it.
# ----------------------------------------------------------------------


def test_raw_to_pct_square_curve_endpoints():
    """Endpoints are preserved: the min step index (0) maps to 0%, the
    max step index (50) maps to 100%."""
    bridge = VolumeBridge()
    _set_range(bridge)
    assert bridge._raw_to_pct(IDX_MIN) == 0
    assert bridge._raw_to_pct(IDX_MAX) == 100


@pytest.mark.parametrize(
    ("step_index", "expected_pct"),
    [
        (18, 13),  # observed Mac 13%: (18/50)^2 = 12.96%
        (25, 25),  # observed Mac 25%: (25/50)^2 = 25%
        (35, 49),  # one quantized side of Mac 50%
        (36, 52),  # the other quantized side of Mac 50%
        (40, 64),  # observed screenshot: Mac 64%, formerly JTS 31%
        (43, 74),  # expected quantized Mac 75%
    ],
)
def test_raw_to_pct_inverts_observed_macos_step_transfer(
    step_index: int,
    expected_pct: int,
):
    """The square curve reproduces live Mac slider points and the expected
    one-step quantization around 50% and 75%."""
    bridge = VolumeBridge()
    _set_range(bridge)
    assert bridge._raw_to_pct(step_index) == expected_pct


def test_raw_to_pct_does_not_treat_physical_db_as_slider_percent():
    """The logged dB range proves the advertised physical scale, but physical
    amplitude is not the visible Mac slider. Step 40 is -10 dB: amplitude
    normalization produced the broken 31%, while the step inverse is 64%."""
    bridge = VolumeBridge()
    _set_range(bridge)
    assert bridge._raw_to_pct(40) == 64


def test_raw_to_pct_clamps_out_of_range_values():
    """Defensive: if the mixer reports a step outside the declared range
    (unusual but possible during a transient), clamp to [0, 100]."""
    bridge = VolumeBridge()
    _set_range(bridge)
    assert bridge._raw_to_pct(-10) == 0   # below step 0 (< -50 dB)
    assert bridge._raw_to_pct(60) == 100  # above step 50 (> 0 dB)


def test_raw_to_pct_degenerate_range_returns_50():
    """If somehow max == min, return 50 — sane default avoids
    division-by-zero crash and keeps the daemon running."""
    bridge = VolumeBridge()
    bridge._vol_min = 50
    bridge._vol_max = 50
    assert bridge._raw_to_pct(50) == 50


# ----------------------------------------------------------------------
# Mixer events -> POST. The bridge reads only when the control FDs say the
# host moved something; nothing runs in between.
# ----------------------------------------------------------------------


async def _until(predicate, *, turns: int = 200) -> None:
    for _ in range(turns):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


async def test_mixer_event_posts_once(monkeypatch):
    """One host slider move produces exactly one POST."""
    mixer = _FakeMixer(raw=25)  # step 25/50 -> 25%
    bridge = _bridge_on(mixer)
    posted: list[int] = []

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    task = asyncio.create_task(bridge.run())
    try:
        await _until(lambda: posted == [25])
        mixer.emit(40)  # step 40/50 -> 64%
        await _until(lambda: posted == [25, 64])
        await settle(200)
        assert posted == [25, 64]
        assert mixer.handled == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_repeated_identical_observation_is_deduplicated(monkeypatch):
    """A mixer event that does not change the value POSTs nothing."""
    mixer = _FakeMixer(raw=IDX_MAX)
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    posted: list[int] = []

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    await bridge._observe()
    await bridge._observe()
    await bridge._observe()
    assert posted == [100]


@pytest.mark.parametrize("raw", [0, 18, 25, 43])
async def test_observe_reads_capture_volume_not_merged_playback_default(
    monkeypatch, raw,
):
    """_observe() must read the capture half, not the merged element's
    playback default modeled by _FakeMixer.playback (#4209)."""
    mixer = _FakeMixer(raw=raw)
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    posted: list[int] = []

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    await bridge._observe()
    assert posted == [bridge._raw_to_pct(raw)]


async def test_mute_overrides_to_zero(monkeypatch):
    """When the capture switch reports muted, the POSTed percent is 0
    regardless of the volume control's value."""
    mixer = _FakeMixer(raw=20)
    mixer.rec = [0]
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    posted: list[int] = []

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    await bridge._observe()
    assert posted == [0]


async def test_observe_skips_when_mixer_reports_no_values(monkeypatch):
    """An empty read is skipped entirely — don't POST a stale value."""
    mixer = _FakeMixer()
    mixer.getvolume = lambda pcmtype=None, units=None: []  # type: ignore[method-assign]
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    posted: list[int] = []

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    await bridge._observe()
    assert posted == []


def test_ceiling_stays_within_handoff_latency_budget():
    # Bounds the USB source-handoff volume-mismatch window (a declined move
    # pinned at the ceiling, then an unattributed jump once the host starts
    # playback — see the prose above the constants in volume_bridge.py) under
    # the ~10 s household-perception budget that window must stay under.
    assert POST_RETRY_CEILING_SEC <= 10.0


def test_post_retry_max_sec_covers_the_measurement_ceiling():
    """POST_RETRY_MAX_SEC must be at least the guided-measurement's hard
    wall-clock ceiling, so a slider move declined during a measurement is
    still re-presented once the hold lifts."""
    assert POST_RETRY_MAX_SEC >= session_volume_plan.MAX_WALL_CLOCK_CEILING_S


async def test_declined_startup_snapshot_is_not_retried(monkeypatch):
    """A restarted bridge re-reads the mixer, but that snapshot predates any
    proof of a host action. Declined, it is dropped rather than re-presented
    forever; the next real move is retried normally."""
    mixer = _FakeMixer(raw=41)  # step 41/50 -> 67%
    bridge = _ready_bridge(mixer)
    posted: list[tuple[int, bool]] = []

    async def _decline(pct: int, *, initial: bool = False) -> bool:
        posted.append((pct, initial))
        return False

    monkeypatch.setattr(bridge, "_post", _decline)

    task = asyncio.create_task(bridge.run())
    try:
        await _until(lambda: posted == [(67, True)])
        await settle(200)
        assert posted == [(67, True)]
        assert bridge._retry_task is None

        mixer.emit(25)  # a real host move -> 25%
        await _until(lambda: len(posted) == 2)
        assert posted[1] == (25, False)
        assert bridge._retry_task is not None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_declined_host_move_retry_backoff_is_bounded(monkeypatch):
    """A declined host move is re-presented until accepted, on a capped
    exponential backoff: the true slider position lands within one
    ceiling-length window of the source going active, without an unbounded
    HTTP + mux IPC rate while it waits."""
    bridge = _ready_bridge(_FakeMixer())
    bridge._last_published_pct = 25  # a prior accepted value

    attempts = 0

    async def _decline_then_accept(pct: int, *, initial: bool = False) -> bool:
        nonlocal attempts
        attempts += 1
        return attempts >= 8

    monkeypatch.setattr(bridge, "_post", _decline_then_accept)

    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def _record_sleep(delay):
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)
    await bridge._publish(64)
    assert bridge._retry_task is not None
    await bridge._retry_task

    expected: list[float] = []
    delay = POST_RETRY_INTERVAL_SEC
    for _ in range(len(delays)):
        expected.append(delay)
        delay = min(delay * POST_RETRY_BACKOFF_FACTOR, POST_RETRY_CEILING_SEC)
    assert delays == expected
    assert max(delays) == POST_RETRY_CEILING_SEC
    assert bridge._last_published_pct == 64


async def test_declined_host_move_retry_abandons_after_the_cap(monkeypatch):
    """A move declined for the OTHER reason — volume_coordinator's
    inactive-source gate, which has no natural expiry — must not retry
    every POST_RETRY_CEILING_SEC for the life of the process."""
    monkeypatch.setattr("jasper.volume.volume_bridge.POST_RETRY_INTERVAL_SEC", 0.001)
    monkeypatch.setattr("jasper.volume.volume_bridge.POST_RETRY_CEILING_SEC", 0.001)
    monkeypatch.setattr("jasper.volume.volume_bridge.POST_RETRY_MAX_SEC", 0.005)
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)

    bridge = _ready_bridge(_FakeMixer())
    bridge._last_published_pct = 25  # a prior accepted value
    attempts = 0

    async def _decline(pct: int, *, initial: bool = False) -> bool:
        nonlocal attempts
        attempts += 1
        return False

    monkeypatch.setattr(bridge, "_post", _decline)

    await bridge._publish(64)
    task = bridge._retry_task
    assert task is not None

    await asyncio.wait_for(task, timeout=2.0)

    assert task.done()
    # 1 initial POST from _publish + 5 retries on the fake clock before
    # elapsed (0.005 s) reaches the 0.005 s cap.
    assert attempts == 6
    assert bridge._last_published_pct == 25  # never accepted; unchanged

    calls_at_finish = attempts
    await settle(200)
    assert attempts == calls_at_finish  # _post not called again after done


async def test_new_move_replaces_the_value_being_retried(monkeypatch):
    """A fresh slider move must not inherit the backoff of a now-stale value:
    it is attempted immediately and the old retry is dropped."""
    bridge = _ready_bridge(_FakeMixer())
    bridge._last_published_pct = 25
    posted: list[int] = []

    async def _decline(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return False

    monkeypatch.setattr(bridge, "_post", _decline)

    await bridge._publish(64)
    stale = bridge._retry_task
    assert stale is not None
    await bridge._publish(36)

    assert posted == [64, 36]
    assert stale.cancelled()
    assert bridge._retry_task is not stale


async def test_marks_only_unchanged_startup_snapshot_as_initial(monkeypatch):
    """A bridge restart labels discovery state, but a later host move is
    intent — and only intent may clear a mute latched by another surface."""
    mixer = _FakeMixer(raw=40)
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    posted: list[tuple[int, bool]] = []

    async def _decline(pct: int, *, initial: bool = False) -> bool:
        posted.append((pct, initial))
        return False

    monkeypatch.setattr(bridge, "_post", _decline)

    await bridge._observe()
    assert bridge._retry_task is None  # snapshot: one attempt, no retry
    mixer.raw = 25
    await bridge._observe()
    mixer.raw = 40  # back to the startup value
    await bridge._observe()

    assert posted == [(64, True), (25, False), (64, False)]
    assert bridge._retry_task is not None


async def test_unchanged_mixer_event_does_not_disturb_a_pending_retry(
    monkeypatch,
):
    """A wake that carries no percent change must not cancel the in-flight
    retry and restart its backoff at the base interval."""
    mixer = _FakeMixer(raw=40)
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    bridge._last_observed_pct = 25
    bridge._host_moved = True
    posted: list[int] = []

    async def _decline(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return False

    monkeypatch.setattr(bridge, "_post", _decline)

    await bridge._observe()  # 25 -> 64, declined, retry armed
    armed = bridge._retry_task
    assert armed is not None
    await bridge._observe()  # same value: nothing to say
    assert posted == [64]
    assert bridge._retry_task is armed


async def test_observe_skips_capture_switch_when_the_card_has_none(monkeypatch):
    """`_open_mixer` only requires the volume control. On a gadget descriptor
    without `c_mute_present` the simple-mixer element has no capture switch
    and `getrec()` raises, so it must not be called."""
    mixer = _FakeMixer(raw=40)

    def _no_switch():
        raise AssertionError("getrec() called on a card with no capture switch")

    mixer.getrec = _no_switch  # type: ignore[method-assign]
    bridge = _ready_bridge(mixer)
    bridge._has_switch = False
    bridge._mixer = mixer
    posted: list[int] = []

    async def _accept(pct: int, *, initial: bool = False) -> bool:
        posted.append(pct)
        return True

    monkeypatch.setattr(bridge, "_post", _accept)

    await bridge._observe()
    assert posted == [64]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"percent": 31, "observation_applied": False}, False),
        ({"percent": 64, "observation_applied": True}, True),
        ("not-a-mapping", None),  # 2xx that proves nothing
    ],
)
async def test_post_requires_application_acknowledgement(payload, expected):
    """A 2xx response only counts as delivered when jasper-control confirms
    that the source-active gate accepted the observation."""

    class _Response:
        ok = True
        status = 200

        def json(self):
            return payload

    class _Control:
        async def set_volume(
            self,
            pct,
            *,
            source,
            observation_initial=None,
        ):
            assert pct == 64
            assert source == "usbsink"
            assert observation_initial is False
            return _Response()

    bridge = VolumeBridge()
    bridge._control = _Control()

    assert await bridge._post(64) is expected


@pytest.mark.parametrize("accepted", [False, True])
async def test_unanswered_startup_snapshot_is_retried(monkeypatch, accepted):
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    monkeypatch.setattr("jasper.volume.volume_bridge.POST_RETRY_MAX_SEC", 10)
    mixer = _FakeMixer(raw=41)
    bridge = _ready_bridge(mixer)
    bridge._mixer = mixer
    attempts: list[tuple[int, bool]] = []

    async def _answer(pct: int, *, initial: bool = False) -> bool | None:
        attempts.append((pct, initial))
        return accepted if len(attempts) >= 3 else None

    monkeypatch.setattr(bridge, "_post", _answer)
    await bridge._observe()
    assert attempts == [(67, True)]
    assert bridge._retry_task is not None
    await bridge._retry_task
    assert attempts == [(67, True)] * 3
    assert bridge._last_published_pct == (67 if accepted else None)


def test_raw_step_index_matches_pyalsaaudio_normalized_percent():
    """jts3 hardware, step 41 of 0..50: pyalsaaudio's
    DEFAULT (linear, normalized) percent view reports 82, which is NOT a
    listening level; the bridge's own curve maps that slider position to 67."""
    bridge = VolumeBridge()
    _set_range(bridge)
    assert round(41 * 100 / (IDX_MAX - IDX_MIN)) == 82
    assert bridge._raw_to_pct(41) == 67
