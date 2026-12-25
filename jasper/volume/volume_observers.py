# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Inbound source-volume observers for the volume coordinator.

When the user moves the Spotify app's slider or a Bluetooth phone's volume,
the observer feeds that into the coordinator's canonical `listening_level`.

Spotify is polled: a 1 Hz tick reads librespot's state file while Spotify is
the active source. A Bluetooth phone's volume is pushed: bluealsa signals it,
`jasper.local_sources.source_events` hands it to `note_bluetooth_volume`, and
that wakes the tick. Until the first signal of a connection, one read of BlueZ
gives the level. AirPlay and USB sink never come through here: both post
to jasper-control (shairport's volume hook, ADR-0206; the usbsink daemon's
`source="usbsink"`).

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
from typing import Optional

from jasper.bluetooth.avrcp import a2dp_sink_volume
from jasper.local_sources import librespot_state
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import Source
from jasper.volume.volume_coordinator import VolumeCoordinator
from jasper.volume.volume_reconcile import read_fader_hold
from jasper.volume.volume_scales import bt_volume_to_listening_level

logger = logging.getLogger("jasper.volume_observers")


class VolumeObserver:
    """Feeds the active source's volume changes into the coordinator.
    One instance covers Spotify and Bluetooth; USB sink's host-volume
    observer lives in `jasper.volume.volume_bridge`. Per-source last-seen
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
        # Last value seen per source (in source-native units), so we
        # only fire `observe_source_volume` on actual change. None
        # means "haven't observed this source yet" → first observed
        # value will sync the coordinator to the source's current
        # level (correct behavior for source-just-became-active).
        self._last_seen: dict[Source, Optional[float]] = {
            Source.SPOTIFY: None,
            Source.BLUETOOTH: None,
        }
        # Renderer values are not unique transition identities: two rapid
        # mutes can both present zero, and two phones can both present 50%.
        # Track the coordinator's mute token (Spotify) or the phone connection
        # (Bluetooth) alongside the native value.
        self._last_seen_revision: dict[Source, str | int | None] = {
            Source.SPOTIFY: None,
            Source.BLUETOOTH: None,
        }
        # The phone's last signalled volume (0-127), the bluealsa PCM that
        # signalled it, and a count that changes with each new connection and
        # with its first signal.
        self._bluetooth_volume: int | None = None
        self._bluetooth_pcm: str | None = None
        self._bluetooth_connection = 0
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
            self._bluetooth_pcm = pcm
            self._bluetooth_connection += 1
        self._bluetooth_volume = volume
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
            if current_active in self._last_seen:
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
                    Source.BLUETOOTH, float(bluetooth_volume),
                )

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
        revision: str | int | None
        move: int | None = None
        if source == Source.BLUETOOTH:
            revision = self._bluetooth_connection
            # The speaker moves by the phone's own move. 0 is a connection's
            # first reading, so a move of less than a point waits for more.
            # See ADR-0503.
            move = 0
            if last is not None and revision == last_revision:
                move = (
                    bt_volume_to_listening_level(int(value))
                    - bt_volume_to_listening_level(int(last))
                )
                if move == 0:
                    return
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
            # uncached, for the next poll; a zero (mute) still lands (ADR-0455).
            if value > 0 and await read_fader_hold() == "held":
                return
            # If the call raises, the level may have moved already. The retry is
            # a first reading then, which does not add the same move again.
            self._last_seen[source] = None
            accepted = await self._coord.observe_source_volume(
                source,
                value,
                move=move,
            )
            # A declined observation has not crossed the coordinator's
            # source/mute/echo policy. Do not cache it as truth: retry on the
            # next bounded poll even if the renderer value remains unchanged.
            self._last_seen[source] = value if accepted else last
            if accepted:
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
        connection = self._bluetooth_connection
        if (
            self._bluetooth_volume is not None
            or self._last_seen_revision[Source.BLUETOOTH] == connection
        ):
            return self._bluetooth_volume
        volume = await a2dp_sink_volume()
        # A signal that lands during the read wins.
        return volume if connection == self._bluetooth_connection else self._bluetooth_volume
