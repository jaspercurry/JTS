# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The USB host's volume slider, read from the gadget's ALSA mixer.

The UAC2 gadget shows the host's slider as two capture controls on the Pi:
"PCM Capture Volume" (an integer) and "PCM Capture Switch" (the host's mute).
jasper-mux runs one :class:`VolumeBridge`, which gives each move to
``VolumeObserver.note_host_volume`` in percent. Nothing is written back to the
slider. See ADR-0281 and ADR-0513.

The kernel wakes us through the mixer's poll descriptors, so nothing runs
between two moves.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from types import ModuleType
from typing import Any

from jasper.platform.log_event import log_event
from jasper.output.usbgadget import UAC2_CARD_NAME

logger = logging.getLogger(__name__)


# ALSA's simple-mixer layer merges the card's "PCM Capture Volume" and "PCM
# Capture Switch" into this one element, and the USB mic export's "PCM Playback
# *" pair too. The names are fixed by the kernel's u_audio driver;
# `c_fu_vol_name` in the gadget script sets only the host-visible label.
MIXER_ELEMENT_NAME = "PCM"


def _load_alsaaudio() -> ModuleType:
    """Import the Linux-only mixer binding without breaking non-Linux tooling."""

    import alsaaudio  # type: ignore[import-not-found]

    return alsaaudio


class VolumeBridge:
    """Gives each move of the host's slider to ``on_move``, in percent, and
    ``None`` when the mixer that gave them is gone.

    ``enabled_marker`` is the file that exists while the household has USB
    input on. Each ALSA call runs in a worker thread, one at a time: the
    caller's event loop also picks the audible source.
    """

    def __init__(
        self,
        on_move: Callable[[int | None], None],
        *,
        enabled_marker: str,
        card_name: str = UAC2_CARD_NAME,
        retry_interval_sec: float = 5.0,
        alsaaudio_module: ModuleType | None = None,
    ) -> None:
        self._on_move = on_move
        self._enabled_marker = enabled_marker
        self._card_name = card_name
        self._retry_interval = retry_interval_sec
        self._alsa = alsaaudio_module
        self._mixer: Any | None = None
        # The control's range is the kernel's STEP INDEX (0 to its step count),
        # NOT dB; u_audio publishes dB only as the control's TLV.
        self._vol_min = 0
        self._vol_max = 0
        self._has_switch = False
        # The fault that the log already names, so that a lasting one is one
        # line, not one for each retry.
        self._reported_fault: str | None = None

    async def run(self) -> None:
        """Watch the slider while USB input is on. A mixer that is not there,
        or that breaks (the gadget was composed again), is opened again."""
        while True:
            if self._enabled():
                try:
                    await self._watch_mixer()
                except Exception as e:  # noqa: BLE001 — must not stop the caller
                    self._report_fault(e)
            else:
                self._reported_fault = None
            await asyncio.sleep(self._retry_interval)

    def _enabled(self) -> bool:
        return os.path.exists(self._enabled_marker)

    def _report_fault(self, error: Exception) -> None:
        fault = f"{type(error).__name__}: {error}"
        if fault == self._reported_fault or not self._enabled():
            return  # With USB input off, the card goes away as it must.
        self._reported_fault = fault
        log_event(
            logger,
            "usbsink.volume_bridge_unavailable",
            reason=fault,
            retry_sec=self._retry_interval,
            # The marker exists before the gadget has made its card.
            level=(
                logging.INFO if isinstance(error, FileNotFoundError)
                else logging.WARNING
            ),
        )

    async def _watch_mixer(self) -> None:
        """Report moves until the mixer breaks, then raise."""
        try:
            fds = await asyncio.to_thread(self._open_mixer)
            # The value at open is the mixer's state, not a move of the host:
            # it must not change a level or a mute that was set since.
            last = await asyncio.to_thread(self._read_percent)
            self._reported_fault = None
            while True:
                await _readable(fds)
                percent = await asyncio.to_thread(self._read_percent)
                if percent != last:
                    last = percent
                    self._on_move(percent)
        finally:
            mixer, self._mixer = self._mixer, None
            if mixer is not None:
                # The next mixer can start at any level, and a move that still
                # waits for USB to become active is not that level.
                self._on_move(None)
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(mixer.close)

    def _open_mixer(self) -> list[int]:
        """Open the card's mixer element, read its range, and return the file
        descriptors that signal a change."""
        alsa = self._alsa = self._alsa or _load_alsaaudio()
        # `cards()` returns ALSA card IDs (the `amixer -c` argument);
        # `card_name()` returns the driver's pretty name and does NOT match.
        indexes = dict(zip(alsa.cards(), alsa.card_indexes()))
        if self._card_name not in indexes:
            raise FileNotFoundError(
                f"card {self._card_name!r} not in {sorted(indexes)}",
            )
        mixer = self._mixer = alsa.Mixer(
            control=MIXER_ELEMENT_NAME, cardindex=indexes[self._card_name],
        )
        # The USB mic export's playback half alone also makes this element.
        if "Capture Volume" not in mixer.volumecap():
            raise RuntimeError(
                f"card {self._card_name!r} exposes no capture volume — "
                "is the gadget descriptor missing c_volume_present=1?",
            )
        # A descriptor without c_mute_present gives no switch, and getrec()
        # raises on it.
        self._has_switch = "Capture Mute" in mixer.switchcap()
        self._vol_min, self._vol_max = mixer.getrange(
            pcmtype=alsa.PCM_CAPTURE, units=alsa.VOLUME_UNITS_RAW,
        )
        db_min, db_max = mixer.getrange(
            pcmtype=alsa.PCM_CAPTURE, units=alsa.VOLUME_UNITS_DB,
        )
        log_event(
            logger,
            "usbsink.volume_bridge_started",
            card=self._card_name,
            switch=self._has_switch,
            # `range=0..50 db=-50.0..0.0` says that the advertised range stuck.
            # ALSA reports dB in hundredths.
            range=f"{self._vol_min}..{self._vol_max}",
            db=f"{db_min / 100:.1f}..{db_max / 100:.1f}",
        )
        return [int(fd) for fd, _mask in mixer.polldescriptors()]

    def _read_percent(self) -> int:
        """The slider now, 0 while the host is muted."""
        mixer, alsa = self._mixer, self._alsa
        assert mixer is not None and alsa is not None
        # Takes the pending events, else the descriptor stays readable. It is
        # also the call that raises when the card is gone.
        mixer.handleevents()
        # The merged "PCM" element also has a playback half whenever the USB
        # mic export is on (p_chmask=1); an unqualified getvolume() then
        # returns the kernel's playback default (80/100).
        raw = int(mixer.getvolume(
            units=alsa.VOLUME_UNITS_RAW, pcmtype=alsa.PCM_CAPTURE,
        )[0])
        # getrec() is the capture switch: 0 on a muted channel.
        if self._has_switch and not all(mixer.getrec()):
            return 0
        return self._raw_to_pct(raw)

    def _raw_to_pct(self, raw: int) -> int:
        """THE volume curve: raw mixer STEP INDEX -> JTS 0-100 percent.

        The kernel u_audio control reports a 0-based step index, not dB. On
        the live Mac/UAC2 path, macOS maps its visible slider fraction to approximately the square root of
        that normalized step index. The bridge must invert that transfer:

            visible_fraction = normalized_step_fraction ** 2

        Hardware points pin the contract: Mac 13% -> step 18/50 -> 12.96%;
        Mac 25% -> step 25/50 -> 25%; and Mac 64% -> step 40/50 -> 64%.
        The prior physical-dB-to-amplitude conversion double-applied a
        perceptual correction: step 40 is -10 dB and became 31.6%, producing
        the observed Mac 64% / JTS 31% mismatch.

        This is one END of a two-ended contract. The other end is
        jasper.volume.volume_curve.percent_to_db, which turns the resulting
        listening_level back into a CamillaDSP output dB over the SAME
        -50 dB floor we advertise to the host. Keep the two aligned:
        host slider -> UAC2 step index (over the advertised -50..0 dB) ->
        _raw_to_pct (here) ->
        listening_level -> percent_to_db.

        The control's physical dB range is only logged: it proves that configfs
        accepted the intended range. It is not the Mac slider's displayed
        percent and must not be amplitude-normalized.
        """
        span = self._vol_max - self._vol_min
        if span <= 0:
            return 50  # degenerate step range; pick something sane
        step_fraction = (raw - self._vol_min) / span
        step_fraction = max(0.0, min(1.0, step_fraction))
        pct = step_fraction * step_fraction * 100.0
        return max(0, min(100, round(pct)))


async def _readable(fds: list[int]) -> None:
    """Wait until one of ``fds`` is readable. The readers go before the return:
    a descriptor stays readable until the worker thread has read it, and each
    pass of the loop would call them again."""
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    for fd in fds:
        loop.add_reader(fd, ready.set)
    try:
        await ready.wait()
    finally:
        for fd in fds:
            loop.remove_reader(fd)
