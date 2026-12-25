# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Inbound source-volume observers for the volume coordinator.

When the user moves the Spotify app's slider, a Bluetooth phone's volume or a
USB host's volume, the observer feeds that into the coordinator's canonical
`listening_level`.

Spotify is polled: a 1 Hz tick reads librespot's state file while Spotify is
the active source. A Bluetooth phone's volume is pushed: bluealsa signals it,
`jasper.local_sources.source_events` hands it to `note_bluetooth_volume`, and
that wakes the tick. Until the first signal of a connection, one read of BlueZ
gives the level. A USB host's move is pushed too: `volume_bridge` hands it to
`note_host_volume`, and it waits there until USB is the active source
(ADR-0513). AirPlay never comes through here: shairport's volume hook posts to
jasper-control (ADR-0206).

Echo prevention belongs to the coordinator: an observation matching a
value it wrote within ECHO_WINDOW_SEC is ignored as its own echo.

jasper-mux runs the one observer (ADR-0455). Mux performs every source
handoff itself (ADR-0150), so the observer only reads sliders and runs the
reconciler. Mux never receives MEASURE_PAUSE: its own test-lane lease raises
the coordinator's measurement gate, and jasper-control's measurement hold is
the backstop.

"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Optional

from jasper.bluetooth.avrcp import a2dp_sink_volume
from jasper.local_sources import librespot_state
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import Source
from jasper.volume.volume_coordinator import VolumeCoordinator
from jasper.volume.volume_reconcile import read_fader_hold
from jasper.volume.volume_scales import BT_VOLUME_MAX, bt_volume_to_listening_level

logger = logging.getLogger("jasper.volume_observers")

# How long a USB host's move waits for USB to become the active source. Longer
# than any guided measurement
# (jasper.active_speaker.session_volume_plan.MAX_WALL_CLOCK_CEILING_S), so a
# move during one lands when it ends.
HOST_MOVE_KEEP_SEC = 3600.0


class VolumeObserver:
    """Feeds the active source's volume changes into the coordinator.
    One instance covers Spotify, Bluetooth and USB. Per-source last-seen
    state makes change detection cheap.

    The observer runs as one asyncio task and is started/stopped by
    jasper-mux's ``run``. Cancelling the task is the documented
    shutdown path."""

    POLL_INTERVAL_SEC = 1.0
    # Half CamillaDSP's 400 ms fader ramp, so a held volume key is one
    # continuous ramp, not one restarted at every step.
    WAKE_SPACING_SEC = 0.2

    def __init__(
        self,
        coordinator: VolumeCoordinator,
        *,
        librespot_state_path: str = librespot_state.DEFAULT_PATH,
    ) -> None:
        self._coord = coordinator
        self._librespot_state_path = librespot_state_path
        # Last value seen per source, in percent, so `observe_source_volume`
        # fires on a real change only. None: this source just became active,
        # so its next value is a first one.
        self._last_seen: dict[Source, Optional[float]] = {
            Source.SPOTIFY: None,
            Source.BLUETOOTH: None,
            Source.USBSINK: None,
        }
        # Renderer values are not unique transition identities: two rapid
        # mutes can both present zero, and two phones can both present 50%.
        # Track the coordinator's mute token (Spotify) or the phone connection
        # (Bluetooth) alongside the native value.
        self._last_seen_revision: dict[Source, str | float | None] = {
            Source.SPOTIFY: None,
            Source.BLUETOOTH: None,
            Source.USBSINK: None,
        }
        # The phone's volume (0-127), the bluealsa PCM that signalled it (None
        # while it is BlueZ's copy), and a count that changes when the next
        # reading is a first one. See ADR-0503.
        self._bluetooth_volume: int | None = None
        self._bluetooth_pcm: str | None = None
        self._bluetooth_connection = 0
        # The USB host's last move, in percent, and when it came (monotonic).
        self._host_volume: int | None = None
        self._host_moved_at = 0.0
        self._wake = asyncio.Event()
        # Last observed active_source (idle / airplay / spotify / bt).
        self._last_active_source: Source | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run())
        logger.info(
            "volume observer started (poll=%.1fs)", self.POLL_INTERVAL_SEC,
        )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._task = None

    def note_bluetooth_volume(self, pcm: str, volume: int | None) -> None:
        """Take a phone's volume (0-127) and wake the tick. ``None`` forgets
        ``pcm``: it was just created, or it is gone."""
        if volume is None:
            if self._bluetooth_pcm in (None, pcm):
                self._bluetooth_pcm = self._bluetooth_volume = None
                self._bluetooth_connection += 1
            return
        if pcm != self._bluetooth_pcm:
            # The phone's own level can follow BlueZ's copy with no touch, and
            # BlueZ answers 127 until it has one. See ADR-0503.
            copy = self._bluetooth_volume or 0
            if self._bluetooth_pcm or not volume <= copy < BT_VOLUME_MAX:
                self._bluetooth_connection += 1
            self._bluetooth_pcm = pcm
        self._bluetooth_volume = volume
        self._wake.set()

    def note_host_volume(self, percent: int) -> None:
        """Take a move of the USB host's slider and wake the tick."""
        self._host_volume = percent
        self._host_moved_at = time.monotonic()
        self._wake.set()

    async def _run(self) -> None:
        # Reported on its edges only: at 1 Hz a per-tick line is 3,600 an
        # hour, and a held fault says nothing the first one did not.
        consecutive_failures = 0
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if not consecutive_failures:
                    log_event(logger, "volume.observer_tick_failed",
                              level=logging.WARNING,
                              error=f"{type(e).__name__}: {e}")
                consecutive_failures += 1
            else:
                if consecutive_failures:
                    log_event(logger, "volume.observer_tick_recovered",
                              consecutive_failures=consecutive_failures)
                    consecutive_failures = 0
            await asyncio.sleep(self.WAKE_SPACING_SEC)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(
                    self.POLL_INTERVAL_SEC - self.WAKE_SPACING_SEC,
                ):
                    await self._wake.wait()
            self._wake.clear()

    async def _tick(self) -> None:
        try:
            current_active = await self._coord.active_source()
        except Exception as e:  # noqa: BLE001
            logger.debug("active_source query failed: %s", e)
            current_active = None
        if current_active is not None and current_active != self._last_active_source:
            # A host's slider is heard only when it moves, so USB starting is
            # not a new reading: it would undo a level that was set since.
            if current_active in self._last_seen and current_active != Source.USBSINK:
                # A source becoming audible is a fresh confirmation
                # point even if its protocol volume equals the last
                # cached value from an older session. Forward one
                # observation so push-mode guards can self-heal.
                self._last_seen[current_active] = None
                self._last_seen_revision[current_active] = None
            self._last_active_source = current_active

        if current_active == Source.SPOTIFY:
            spotify_pct = await self._read_spotify_percent()
            if spotify_pct is not None:
                await self._maybe_observe(Source.SPOTIFY, float(spotify_pct))
        elif current_active == Source.BLUETOOTH:
            bluetooth_volume = await self._read_bluetooth_volume()
            if bluetooth_volume is not None:
                await self._maybe_observe(
                    Source.BLUETOOTH,
                    float(bt_volume_to_listening_level(bluetooth_volume)),
                )
        elif (
            current_active == Source.USBSINK
            and self._host_volume is not None
            and time.monotonic() - self._host_moved_at < HOST_MOVE_KEEP_SEC
        ):
            await self._maybe_observe(Source.USBSINK, float(self._host_volume))

        # Self-healing convergence backstop; internally gated and idempotent.
        # See `VolumeCoordinator.maybe_reconcile_camilla` for the gates.
        try:
            await self._coord.maybe_reconcile_camilla(source=current_active)
        except Exception as e:  # noqa: BLE001
            # Should never raise (the method swallows internally),
            # but never let a reconcile bug bring down the observer
            # — observation is the more important responsibility.
            logger.warning("reconciler raised %s; skipping", e)

    async def _maybe_observe(self, source: Source, value: float) -> None:
        last = self._last_seen[source]
        last_revision = self._last_seen_revision[source]
        revision: str | float | None
        if source == Source.BLUETOOTH:
            revision = self._bluetooth_connection
        elif source == Source.USBSINK:
            revision = self._host_moved_at
        else:
            revision = self._coord.source_observation_revision(source)
        # First observation per source DOES propagate: Spotify's cloud
        # restores its own volume per account, and listening_level follows
        # it. Later ones propagate only on a real change.
        if (
            last is None
            or abs(value - last) > 0.5
            or revision != last_revision
        ):
            # A held fader is a measurement's: a non-zero reading waits,
            # uncached, for the next poll; a zero (mute) still lands. While
            # the hold cannot be read, a host's raise waits too (ADR-0455).
            if value > 0:
                hold = await read_fader_hold()
                if hold == "held" or (
                    hold is not None
                    and source == Source.USBSINK
                    and value > self._coord.get_volume_state().effective_percent
                ):
                    return
            accepted = await self._coord.observe_source_volume(
                source,
                value,
                initial=source != Source.USBSINK
                and (last is None or revision != last_revision),
            )
            # A declined observation has not crossed the coordinator's
            # source/mute/echo policy. Do not cache it as truth: retry on the
            # next bounded poll even if the renderer value remains unchanged.
            if accepted:
                self._last_seen[source] = value
                self._last_seen_revision[source] = revision

    # ------------------------------------------------------------------
    # Per-source readers — each returns None on "source not active /
    # not reachable" rather than raising, so a missing daemon doesn't
    # crash the observer.
    # ------------------------------------------------------------------

    async def _read_spotify_percent(self) -> Optional[int]:
        """Read librespot's current volume from the state file written
        by the --onevent hook. Returns None when librespot has no
        active session (no recent volume event) or when the file
        doesn't exist yet."""
        return librespot_state.volume_percent(self._librespot_state_path)

    async def _read_bluetooth_volume(self) -> int | None:
        """The phone's last signalled volume (0-127). Before the first signal,
        BlueZ's own copy, once for each connection: a phone that comes back at
        the level it had causes no signal. See ADR-0503."""
        if self._bluetooth_volume is None:
            connection = self._bluetooth_connection
            volume = await a2dp_sink_volume()
            # A signal that lands during the read wins.
            if self._bluetooth_volume is None and connection == self._bluetooth_connection:
                self._bluetooth_volume = volume
        return self._bluetooth_volume
