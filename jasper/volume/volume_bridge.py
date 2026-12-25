# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Observe the host's volume slider via ALSA mixer, route to JTS.

The UAC2 gadget exposes the host's volume slider as ALSA mixer
controls on the Pi side:

  - "PCM Capture Volume"   (integer, range card-defined)
  - "PCM Capture Switch"   (bool — Mac mute toggle)

This module maps the raw value to JTS's 0-100 listening_level by
inverting macOS's observed square-root step transfer (see
`_raw_to_pct`), and POSTs to jasper-control's /volume/set endpoint with
source="usbsink". The endpoint routes through
VolumeCoordinator.observe_source_volume(), which goes through echo
prevention — so a remote twist that triggered an outbound write to the
gadget mixer (we don't actually do this — see ADR-0281) wouldn't bounce
back as a phantom user-side change.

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


# A host move can precede USB activation or arrive during a measurement hold.
# A 30 s retry ceiling held a measured +24.75 dB handoff error too long.
# Startup state is not host intent. An unanswered read can race control startup;
# an explicit decline needs no further attempt.
POST_RETRY_INTERVAL_SEC = 1.0
POST_RETRY_BACKOFF_FACTOR = 2.0
POST_RETRY_CEILING_SEC = 5.0
# Equals jasper.active_speaker.session_volume_plan.MAX_WALL_CLOCK_CEILING_S
# (not imported here — a test pin ties the two): the hard ceiling of any
# guided measurement, so a slider move during one is still re-presented once
# the hold lifts. The OTHER decline producer — jasper.volume.volume_coordinator's
# inactive-source gate — has no ceiling of its own; this cap is what bounds
# it too. Remove when the coordinator answers a decline with a reason code
# the bridge can act on.
POST_RETRY_MAX_SEC = 3600.0

# ALSA's simple-mixer layer merges the card's "PCM Capture Volume" and "PCM
# Capture Switch" into this one element, and the USB mic export's "PCM Playback
# *" pair too. The names are fixed by the kernel's u_audio driver;
# `c_fu_vol_name` in the gadget script sets only the host-visible label.
MIXER_ELEMENT_NAME = "PCM"


def default_control_url() -> str:
    """Where jasper-control listens.

    The /volume/set endpoint accepts an optional `source` field; with
    source="usbsink" the coordinator routes through observe_source_volume
    (echo-prevented) rather than set_listening_level (authoritative). See
    jasper.control.server for the handler."""
    return f"http://127.0.0.1:{CONTROL_PORT}"


def _load_alsaaudio() -> ModuleType:
    """Import the Linux-only mixer binding without breaking non-Linux tooling."""

    import alsaaudio  # type: ignore[import-not-found]

    return alsaaudio


class VolumeBridge:
    """Watches the gadget mixer's control FDs, POSTs changes to jasper-control.

    Lifecycle:
        bridge.run()  # async, blocks until cancelled

    The bridge does NOT cache jasper-control state. Every observed
    mixer change triggers one POST; a declined value (e.g. the
    active-source gate — USB isn't the active source — or a recent
    cross-process write within the persistence echo window; NOT the
    coordinator's own-echo window, which is never stamped for USB) is
    retried with a capped exponential backoff until the controller
    acknowledges it. Accepted values are deduplicated locally, while the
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

        # Read by _open_mixer(). The range is the kernel's STEP INDEX (0 to its
        # step count), NOT dB; u_audio publishes dB only as the control's TLV.
        self._vol_min: int = 0
        self._vol_max: int = 0
        self._has_switch: bool = False

        # Last value we POSTed — dedupes repeated observations.
        # None until jasper-control confirms that the observation was accepted;
        # transport success alone is insufficient because the controller
        # deliberately declines observations from an inactive source.
        self._last_published_pct: Optional[int] = None
        # Last value the mixer reported, and whether the host has moved the
        # slider since startup. Until it has, what we read is state discovery
        # rather than a host action — a restarted bridge must not erase a mute
        # asserted by another surface. The latch stays set once armed, so a
        # move back to the startup value is still intent.
        self._last_observed_pct: Optional[int] = None
        self._host_moved: bool = False
        # Raw step index + mute state behind the most recent _last_observed_pct,
        # carried to _post() purely for the usbsink.volume_observed log fields.
        self._last_raw: Optional[int] = None
        self._last_muted: bool = False
        self._retry_task: Optional[asyncio.Task[None]] = None

        # Simple-mixer handle for the card, None until _open_mixer() succeeds.
        self._mixer: Any | None = None

        # Bound once the mixer opens. The client carries no connection pool, so
        # there's nothing to close on shutdown.
        self._control: Optional[AsyncControlClient] = None

    async def run(self) -> None:
        """Open the gadget mixer, then serve its control-FD events forever.
        Cancellable from the daemon's shutdown path. A mixer that breaks under
        us (the gadget function re-enumerated) is opened again rather than
        exiting."""
        try:
            while True:
                # Defer mixer discovery until run() — at __init__ time the
                # gadget card may not have enumerated yet (init.service has
                # only just returned).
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

    # ------------------------------------------------------------------
    # Mixer event loop
    # ------------------------------------------------------------------

    def _open_mixer(self) -> None:
        """Open the card's simple-mixer element and read its range, or raise
        Unavailable."""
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

    # ------------------------------------------------------------------
    # Observation: read both controls, post if changed
    # ------------------------------------------------------------------

    async def _observe(self) -> None:
        """Read the mixer once and publish the value if it is new."""
        mixer = self._mixer
        assert mixer is not None and self._alsa is not None
        # The merged "PCM" simple element also has a playback half whenever
        # the USB mic export is on (p_chmask=1); an unqualified getvolume()
        # then defaults to PCM_PLAYBACK and returns the kernel's playback
        # default (80/100) instead of this capture control's value.
        values = mixer.getvolume(
            units=self._alsa.VOLUME_UNITS_RAW, pcmtype=self._alsa.PCM_CAPTURE,
        )
        if not values:
            return
        raw = int(values[0])
        muted = False
        if self._has_switch:
            # getrec() reports the capture switch: 0 on a muted channel, and
            # raises on an element that has none. Mute overrides to 0% —
            # better to underrepresent volume than to let a channel through
            # when the user expected silence.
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

    # ------------------------------------------------------------------
    # jasper-control POST
    # ------------------------------------------------------------------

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
            # A successful but unparseable response cannot prove that the
            # source-active gate accepted the observation.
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
    """Raised by _open_mixer() when the gadget mixer can't be read.
    The helper retries with a bounded sleep; `jasper-doctor`'s
    usbsink state check surfaces the underlying cause when the card or
    descriptor stays broken."""
