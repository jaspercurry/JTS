# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for jasper.volume.volume_bridge.VolumeBridge."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from jasper.volume import volume_bridge
from jasper.volume.volume_bridge import MIXER_ELEMENT_NAME, VolumeBridge
from tests._log_events import event_field_maps, event_fields

# The kernel reports the UAC2 volume control as a 0-based STEP INDEX: 0..50 for
# our advertised -50..0 dB / 1 dB-step range.
IDX_MIN = 0
IDX_MAX = 50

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
        self.closed = False
        self.reads = 0
        self.threads: set[int] = set()

    def _pipe(self) -> tuple[int, int]:
        self.threads.add(threading.get_ident())
        if self._fds is None:
            self._fds = os.pipe()
            os.set_blocking(self._fds[0], False)
        return self._fds

    def polldescriptors(self):
        return [(self._pipe()[0], 41)]

    def handleevents(self) -> int:
        with contextlib.suppress(BlockingIOError):  # like ALSA: nothing pending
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
        # Mirrors pyalsaaudio: unqualified getvolume() resolves to the
        # PLAYBACK half whenever the element has one.
        value = self.playback if pcmtype is None else self.raw
        self.reads += 1
        return [value]

    def getrec(self):
        if "Capture Mute" not in self.switches:
            raise RuntimeError("Mixer has no capture switch")
        return list(self.rec)

    def close(self) -> None:
        self.closed = True
        for fd in self._fds or ():
            os.close(fd)

    # --- test-side driver -------------------------------------------------
    def emit(self) -> None:
        """Make the control FD readable, as a host slider move would."""
        assert self._fds is not None
        os.write(self._fds[1], b"x")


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


def _bridge_on(*mixers: _FakeMixer | Exception, **kwargs: Any) -> VolumeBridge:
    """A bridge that opens one of ``mixers`` for each `_open_mixer()`."""
    options: dict[str, Any] = {
        "on_move": lambda _percent: None,
        "enabled_marker": "/nonexistent",
        "alsaaudio_module": _fake_alsaaudio(*mixers),
        **kwargs,
    }
    return VolumeBridge(options.pop("on_move"), **options)


def _bridge_in_range() -> VolumeBridge:
    """A bridge with the range that opening the real mixer leaves."""
    bridge = _bridge_on()
    bridge._vol_min, bridge._vol_max = IDX_MIN, IDX_MAX
    return bridge


# ----------------------------------------------------------------------
# _open_mixer(): range, switch, and what makes the card unusable
# ----------------------------------------------------------------------


@pytest.mark.parametrize("switches", [["Playback Mute", "Capture Mute"], ["Playback Mute"]])
def test_open_reads_the_capture_half_of_the_merged_element(caplog, switches):
    caplog.set_level(logging.INFO, logger=volume_bridge.__name__)
    mixer = _FakeMixer(raw=43)
    mixer.switches = switches
    bridge = _bridge_on(mixer)

    bridge._open_mixer()

    assert (bridge._vol_min, bridge._vol_max) == (IDX_MIN, IDX_MAX)
    assert bridge._read_percent() == 74
    started = event_fields(caplog, "usbsink.volume_bridge_started")
    assert started["db"] == "-50.0..0.0"


def test_open_refuses_an_element_with_only_a_playback_volume():
    """With the USB mic export on, the element exists even when the gadget
    advertises no capture volume."""
    mixer = _FakeMixer()
    mixer.volumes = ["Playback Volume"]
    with pytest.raises(RuntimeError):
        _bridge_on(mixer)._open_mixer()


def test_open_refuses_a_card_that_is_not_there():
    with pytest.raises(FileNotFoundError):
        _bridge_on(card_name="MissingCard")._open_mixer()


# ----------------------------------------------------------------------
# run(): what counts as a move of the host, and what a fault does
# ----------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _running(tmp_path: Path, *mixers: _FakeMixer | Exception, **kwargs: Any):
    """A bridge that runs with USB input on. Yields the moves it reports."""
    marker = tmp_path / "usbsink"
    marker.touch()
    moves: asyncio.Queue[int | None] = asyncio.Queue()
    bridge = _bridge_on(
        *mixers,
        on_move=moves.put_nowait,
        enabled_marker=str(marker),
        retry_interval_sec=0.001,
        **kwargs,
    )
    task = asyncio.create_task(bridge.run())
    try:
        yield moves, marker
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _next(moves: asyncio.Queue[int | None]) -> int | None:
    return await asyncio.wait_for(moves.get(), timeout=5.0)


async def _until(predicate) -> None:
    async with asyncio.timeout(5.0):
        while not predicate():
            await asyncio.sleep(0.001)


async def test_only_a_change_after_the_open_is_a_move(tmp_path):
    """The value at open is not news: it must not undo a level or a mute that
    someone set since. A move back to it is a move."""
    mixer = _FakeMixer(raw=25)
    async with _running(tmp_path, mixer) as (moves, _marker):
        await _until(lambda: mixer.reads == 1)
        for raw, rec, percent in ((40, 1, 64), (40, 0, 0), (25, 1, 25)):
            mixer.raw, mixer.rec = raw, [rec]
            mixer.emit()
            assert await _next(moves) == percent
            seen = mixer.reads
            mixer.emit()  # an event that changes nothing here
            await _until(lambda: mixer.reads > seen)
        assert moves.empty()


async def test_no_alsa_call_runs_on_the_callers_loop(tmp_path):
    """jasper-mux arbitrates the sources on that loop."""
    mixer = _FakeMixer(raw=25)
    async with _running(tmp_path, mixer) as (moves, _marker):
        await _until(lambda: mixer.reads == 1)
        mixer.raw = 40
        mixer.emit()
        await _next(moves)
    assert mixer.closed
    assert mixer.threads
    assert threading.get_ident() not in mixer.threads


async def test_a_mixer_that_breaks_is_opened_again(tmp_path):
    """The gadget is composed again under the process, for example for a new
    speaker name. The last move of the old mixer is taken back, and the new
    mixer's first value is no move either."""
    broken, healthy = _FakeMixer(raw=25), _FakeMixer(raw=50)
    async with _running(
        tmp_path, OSError("not ready"), broken, healthy,
    ) as (moves, _marker):
        await _until(lambda: broken.reads == 1)
        broken.fail = OSError(19, "No such device")
        broken.emit()
        await _until(lambda: healthy.reads == 1)
        assert broken.closed
        assert await _next(moves) is None
        assert moves.empty()
        healthy.raw = 40
        healthy.emit()
        assert await _next(moves) == 64


async def test_a_lasting_fault_is_one_log_line(tmp_path, caplog):
    """The retry is every few seconds, for as long as USB input is on."""
    caplog.set_level(logging.INFO, logger=volume_bridge.__name__)
    tries = 0

    class _NoCard(ModuleType):
        def cards(self):
            nonlocal tries
            tries += 1
            return []

        def card_indexes(self):
            return []

    event = "usbsink.volume_bridge_unavailable"
    async with _running(
        tmp_path, alsaaudio_module=_NoCard("alsaaudio"),
    ) as (_moves, marker):
        await _until(lambda: tries >= 4)
        assert len(event_field_maps(caplog, event)) == 1

        marker.unlink()  # USB input off: nothing to watch, nothing to say
        await asyncio.sleep(0.01)
        settled = tries
        await asyncio.sleep(0.02)
        assert tries == settled

        marker.touch()
        await _until(lambda: len(event_field_maps(caplog, event)) == 2)


async def test_a_missing_binding_does_not_stop_the_caller(tmp_path, monkeypatch):
    """pyalsaaudio is Linux-only; the caller runs without it."""
    tries = 0

    def _missing():
        nonlocal tries
        tries += 1
        raise ImportError("alsaaudio")

    monkeypatch.setattr(volume_bridge, "_load_alsaaudio", _missing)
    async with _running(tmp_path, alsaaudio_module=None):
        await _until(lambda: tries >= 2)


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
    bridge = _bridge_in_range()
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
    bridge = _bridge_in_range()
    assert bridge._raw_to_pct(step_index) == expected_pct


def test_raw_to_pct_does_not_treat_physical_db_as_slider_percent():
    """The logged dB range proves the advertised physical scale, but physical
    amplitude is not the visible Mac slider. Step 40 is -10 dB: amplitude
    normalization produced the broken 31%, while the step inverse is 64%."""
    bridge = _bridge_in_range()
    assert bridge._raw_to_pct(40) == 64


def test_raw_to_pct_clamps_out_of_range_values():
    """Defensive: if the mixer reports a step outside the declared range
    (unusual but possible during a transient), clamp to [0, 100]."""
    bridge = _bridge_in_range()
    assert bridge._raw_to_pct(-10) == 0   # below step 0 (< -50 dB)
    assert bridge._raw_to_pct(60) == 100  # above step 50 (> 0 dB)


def test_raw_to_pct_degenerate_range_returns_50():
    """If somehow max == min, return 50 — sane default avoids
    division-by-zero crash and keeps the bridge running."""
    bridge = _bridge_in_range()
    bridge._vol_min = 50
    bridge._vol_max = 50
    assert bridge._raw_to_pct(50) == 50


def test_raw_step_index_matches_pyalsaaudio_normalized_percent():
    """jts3 hardware, step 41 of 0..50: pyalsaaudio's
    DEFAULT (linear, normalized) percent view reports 82, which is NOT a
    listening level; the bridge's own curve maps that slider position to 67."""
    bridge = _bridge_in_range()
    assert round(41 * 100 / (IDX_MAX - IDX_MIN)) == 82
    assert bridge._raw_to_pct(41) == 67
