# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Observe the host's volume slider via ALSA mixer, route to JTS.

The UAC2 gadget exposes the host's slider as ALSA mixer controls on the Pi:
"PCM Capture Volume" (integer step index) and "PCM Capture Switch" (bool, the
Mac mute toggle). This module maps the raw step to the 0-100 listening_level
(see `_raw_to_pct`) and POSTs it to jasper-control's /volume/set with
source="usbsink", which reaches VolumeCoordinator.observe_source_volume().
JTS never writes the gadget mixer (ADR-0281).

Reads are event-driven: `alsaaudio.Mixer.polldescriptors()` hands over
the control FDs and `asyncio.add_reader` wakes the loop, so nothing runs
between host slider moves.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from types import ModuleType
from typing import Any, Optional

from jasper.platform.control_client import CONTROL_PORT, AsyncControlClient, ControlError
from jasper.platform.log_event import log_event
from jasper.output.usbgadget import UAC2_CARD_NAME

logger = logging.getLogger(__name__)


# A host move can precede USB activation or arrive during a measurement hold,
# and until it lands the level error is audible: keep the retry ceiling short.
# Startup state is not host intent. An unanswered read can race control startup;
# an explicit decline needs no further attempt.
POST_RETRY_INTERVAL_SEC = 1.0
POST_RETRY_BACKOFF_FACTOR = 2.0
POST_RETRY_CEILING_SEC = 5.0
# Equals jasper.active_speaker.session_volume_plan.MAX_WALL_CLOCK_CEILING_S,
# the hard ceiling of a guided measurement (a test ties the two), so a slider
# move during one is still re-presented once the hold lifts. It also bounds the
# coordinator's inactive-source decline, which has no ceiling of its own.
# Remove when a decline carries a reason code that the bridge can act on.
POST_RETRY_MAX_SEC = 3600.0

# ALSA's simple-mixer layer merges the card's "PCM Capture Volume" and "PCM
# Capture Switch" into this one element, and the USB mic export's "PCM Playback
# *" pair too. The names are fixed by the kernel's u_audio driver;
# `c_fu_vol_name` in the gadget script sets only the host-visible label.
MIXER_ELEMENT_NAME = "PCM"


def default_control_url() -> str:
    """Where jasper-control listens."""
    return f"http://127.0.0.1:{CONTROL_PORT}"


def _load_alsaaudio() -> ModuleType:
    """Import the Linux-only mixer binding without breaking non-Linux tooling."""

    import alsaaudio  # type: ignore[import-not-found]

    return alsaaudio


class VolumeBridge:
    """Watches the gadget mixer's control FDs, POSTs changes to jasper-control.

    It does not cache jasper-control state. A declined value (USB is not the
    active source, a measurement holds the fader, or another process wrote the
    level within the persistence echo window) is retried with a capped
    exponential backoff. Accepted values are deduplicated here; the
    coordinator owns source and echo policy.
    """

    def __init__(
        self,
        card_name: str = UAC2_CARD_NAME,
        control_url: str | None = None,
        *,
        discovery_retry_interval_sec: float = 5.0,
        http_timeout_sec: float = 2.0,
        alsaaudio_module: ModuleType | None = None,
    ) -> None:
        self._card_name = card_name
        self._control_url = (control_url or default_control_url()).rstrip("/")
        self._discovery_retry_interval = discovery_retry_interval_sec
        self._http_timeout = http_timeout_sec
        self._alsa = alsaaudio_module

        # The kernel's STEP INDEX range, NOT dB; u_audio publishes dB only as
        # the control's TLV.
        self._vol_min: int = 0
        self._vol_max: int = 0
        self._has_switch: bool = False

        # None until jasper-control confirms that it accepted the observation;
        # transport success alone is not enough, because the controller
        # declines observations from an inactive source.
        self._last_published_pct: Optional[int] = None
        # Until the host has moved the slider, what we read is state discovery
        # and not a host action: a restarted bridge must not erase a mute
        # asserted by another surface. The latch stays set once armed, so a
        # move back to the startup value is still intent.
        self._last_observed_pct: Optional[int] = None
        self._host_moved: bool = False
        # Behind the most recent _last_observed_pct, for the
        # usbsink.volume_observed log fields only.
        self._last_raw: Optional[int] = None
        self._last_muted: bool = False
        self._retry_task: Optional[asyncio.Task[None]] = None

        self._mixer: Any | None = None

        # The client carries no connection pool, so nothing closes it.
        self._control: Optional[AsyncControlClient] = None

    async def run(self) -> None:
        """Open the gadget mixer, then serve its control-FD events forever.
        A mixer that breaks under us (the gadget function re-enumerated) is
        opened again."""
        try:
            while True:
                # Not at __init__: the gadget card may not have enumerated yet.
                try:
                    self._open_mixer()
                except VolumeBridgeUnavailable as e:
                    self._close_mixer()
                    log_event(
                        logger,
                        "usbsink.volume_bridge_unavailable",
                        reason=e,
                        retry_sec=self._discovery_retry_interval,
                        level=logging.WARNING,
                    )
                    await asyncio.sleep(self._discovery_retry_interval)
                    continue
                if self._control is None:
                    self._control = AsyncControlClient(
                        self._control_url, timeout=self._http_timeout,
                    )
                if await self._watch_mixer():
                    await asyncio.sleep(self._discovery_retry_interval)
        except asyncio.CancelledError:
            log_event(logger, "usbsink.volume_bridge_stopping")
            raise
        finally:
            self._cancel_retry()
            self._close_mixer()

    def _open_mixer(self) -> None:
        """Open the card's simple-mixer element and read its range, or raise
        VolumeBridgeUnavailable."""
        try:
            if self._alsa is None:
                self._alsa = _load_alsaaudio()
            alsa = self._alsa
            indexes = dict(zip(alsa.cards(), alsa.card_indexes()))
            # `cards()` returns ALSA card IDs (the `amixer -c` argument);
            # `card_name()` returns the driver's pretty name and does NOT
            # match, so it cannot be used to resolve the index.
            index = indexes.get(self._card_name)
            if index is None:
                raise VolumeBridgeUnavailable(
                    f"card {self._card_name!r} not in {sorted(indexes)}",
                )
            mixer = self._mixer = alsa.Mixer(
                control=MIXER_ELEMENT_NAME, cardindex=index,
            )
            # The USB mic export's playback half alone also makes this element.
            if "Capture Volume" not in mixer.volumecap():
                raise VolumeBridgeUnavailable(
                    f"card {self._card_name!r} exposes no capture volume — "
                    "is the gadget descriptor missing c_volume_present=1?",
                )
            self._has_switch = "Capture Mute" in mixer.switchcap()
            self._vol_min, self._vol_max = mixer.getrange(
                pcmtype=alsa.PCM_CAPTURE, units=alsa.VOLUME_UNITS_RAW,
            )
            db_min, db_max = mixer.getrange(
                pcmtype=alsa.PCM_CAPTURE, units=alsa.VOLUME_UNITS_DB,
            )
        except VolumeBridgeUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            raise VolumeBridgeUnavailable(f"mixer open failed: {e}") from e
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

    def _close_mixer(self) -> None:
        mixer, self._mixer = self._mixer, None
        if mixer is not None:
            with contextlib.suppress(Exception):
                mixer.close()

    async def _watch_mixer(self) -> bool:
        """Publish the current value, then one more on every mixer event.

        Returns True (rather than raising) when the control FDs stop working,
        so run() can back off and rediscover the card.
        """
        mixer = self._mixer
        assert mixer is not None
        loop = asyncio.get_running_loop()
        woken = asyncio.Event()
        broken: list[BaseException] = []

        def _on_readable() -> None:
            # handleevents() drains the control FD. Skipping it would leave
            # the descriptor readable and spin the loop.
            try:
                mixer.handleevents()
            except Exception as e:  # noqa: BLE001
                broken.append(e)
            woken.set()

        fds = [int(fd) for fd, _mask in mixer.polldescriptors()]
        for fd in fds:
            loop.add_reader(fd, _on_readable)
        try:
            while True:
                try:
                    await self._observe()
                except Exception as e:  # noqa: BLE001
                    broken.append(e)
                if broken:
                    log_event(
                        logger,
                        "usbsink.volume_mixer_reset",
                        card=self._card_name,
                        error=broken[0],
                        level=logging.WARNING,
                    )
                    return True
                await woken.wait()
                woken.clear()
        finally:
            for fd in fds:
                loop.remove_reader(fd)
            self._close_mixer()

    async def _observe(self) -> None:
        mixer = self._mixer
        assert mixer is not None and self._alsa is not None
            # With the USB mic export on, "PCM" also has a playback half, and an
            # unqualified getvolume() defaults to PCM_PLAYBACK: it returns the
            # kernel's playback default (80/100), not this capture control.
        values = mixer.getvolume(
            units=self._alsa.VOLUME_UNITS_RAW, pcmtype=self._alsa.PCM_CAPTURE,
        )
        if not values:
            return
        raw = int(values[0])
        muted = False
        if self._has_switch:
            # getrec() reads 0 on a muted channel and raises on an element
            # with no switch.
            muted = any(int(v) == 0 for v in mixer.getrec())
        pct = 0 if muted else self._raw_to_pct(raw)
        if pct == self._last_observed_pct:
            return
        if self._last_observed_pct is not None:
            self._host_moved = True
        self._last_observed_pct = pct
        self._last_raw = raw
        self._last_muted = muted
        await self._publish(pct)

    async def _publish(self, pct: int) -> None:
        await self._cancel_retry_and_wait()
        if pct == self._last_published_pct:
            return
        initial = self._last_published_pct is None and not self._host_moved
        if await self._post_needs_retry(pct, initial=initial):
            self._retry_task = asyncio.create_task(self._retry_declined(pct, initial=initial))

    async def _post_needs_retry(self, pct: int, *, initial: bool) -> bool:
        outcome = await self._post(pct, initial=initial)
        if outcome is True:
            self._last_published_pct = pct
            return False
        return outcome is None or not initial

    async def _retry_declined(self, pct: int, *, initial: bool) -> None:
        started = time.monotonic()
        delay = POST_RETRY_INTERVAL_SEC
        attempts = 0
        while time.monotonic() - started < POST_RETRY_MAX_SEC:
            await asyncio.sleep(delay)
            attempts += 1
            if not await self._post_needs_retry(pct, initial=initial):
                return
            delay = min(delay * POST_RETRY_BACKOFF_FACTOR, POST_RETRY_CEILING_SEC)
        log_event(
            logger,
            "usbsink.volume_retry_abandoned",
            pct=pct,
            attempts=attempts,
            level=logging.DEBUG,
        )

    async def _cancel_retry_and_wait(self) -> None:
        task, self._retry_task = self._retry_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _cancel_retry(self) -> None:
        task, self._retry_task = self._retry_task, None
        if task is not None:
            task.cancel()

    def _raw_to_pct(self, raw: int) -> int:
        """THE volume curve: raw mixer STEP INDEX -> JTS 0-100 percent.

        The kernel u_audio control reports a 0-based step index, not dB. macOS
        sets it to about the square root of its visible slider fraction, so
        invert that:

            visible_fraction = normalized_step_fraction ** 2

        Measured on a Mac: 13% -> step 18/50 -> 12.96%; 25% -> step 25/50 ->
        25%; 64% -> step 40/50 -> 64%.

        This is one END of a two-ended contract. The other end is
        jasper.volume.volume_curve.percent_to_db, which turns the resulting
        listening_level back into a CamillaDSP dB over the SAME -50 dB floor
        we advertise to the host. Keep the two aligned.

        Do not derive the percent from the control's dB range: step 40 is
        -10 dB, which reads as 31.6% in amplitude against the Mac's 64%.
        """
        span = self._vol_max - self._vol_min
        if span <= 0:
            return 50
        step_fraction = (raw - self._vol_min) / span
        step_fraction = max(0.0, min(1.0, step_fraction))
        pct = step_fraction * step_fraction * 100.0
        return max(0, min(100, round(pct)))

    async def _post(self, pct: int, *, initial: bool = False) -> Optional[bool]:
        """True when jasper-control applied the observation, False when it
        deliberately declined it, None when no usable answer came back."""
        if self._control is None:
            return None
        try:
            resp = await self._control.set_volume(
                pct,
                source="usbsink",
                observation_initial=initial,
            )
        except ControlError as e:
            log_event(
                logger,
                "usbsink.volume_post_failed",
                pct=pct,
                error=e,
                level=logging.WARNING,
            )
            return None
        if not resp.ok:
            log_event(
                logger,
                "usbsink.volume_post_bad_status",
                pct=pct,
                status=resp.status,
                level=logging.WARNING,
            )
            return None
        try:
            payload = resp.json()
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            if not payload.get("observation_applied"):
                log_event(
                    logger,
                    "usbsink.volume_observation_deferred",
                    pct=pct,
                    canonical_pct=payload.get("percent", "unknown"),
                    level=logging.DEBUG,
                )
                return False
        else:
            # An unparseable success cannot prove that the observation landed.
            return None
        log_event(
            logger,
            "usbsink.volume_observed",
            pct=pct,
            source="host_slider",
            raw=self._last_raw,
            muted=self._last_muted,
        )
        return True


class VolumeBridgeUnavailable(RuntimeError):
    """Raised by _open_mixer() when the gadget mixer can't be read."""
