# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The 1 Hz drift reconciler: Camilla's fader back to the household level.

``VolumeCoordinator`` owns one and keeps the public entry. A pass is a
preflight with no lease held, then the write under the coordinator's mutation
lease and the measurement gate's write lock (ADR-0213, ADR-0368).
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from jasper.measurement_window.hold import read_measurement_hold
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import Source, VolumeMode, volume_mode
from jasper.volume.volume_curve import main_mute_for_level, percent_to_db
from jasper.camilla.volume_floor import RECONCILE_DRIFT_DB

if TYPE_CHECKING:
    from jasper.volume.volume_carrier import CamillaCarrier
    from jasper.volume.volume_measurement_gate import MeasurementGate

logger = logging.getLogger("jasper.volume_reconcile")


# The hold is read inside the cross-daemon mutation lease that every user
# volume command also waits on; the control client's default is 2 s.
MEASUREMENT_HOLD_READ_TIMEOUT_S = 0.5


async def read_fader_hold() -> str | None:
    """``held`` or ``unreadable`` while jasper-control may hold the fader for
    a measurement, else ``None``. For a fader write made without this
    process's own MEASURE_PAUSE (ADR-0368, ADR-0455).
    """
    hold = await asyncio.to_thread(
        read_measurement_hold, timeout=MEASUREMENT_HOLD_READ_TIMEOUT_S,
    )
    if hold is not None and not hold.get("active"):
        return None
    return "unreadable" if hold is None else "held"


def converged(
    expected_db: float,
    expected_mute: bool,
    current_db: float | None,
    current_mute: bool | None,
) -> bool:
    """Camilla carries the expected level: inside the dead band, mute agreeing.

    An unread fader is not converged; an unread mute flag is no mute drift.
    """
    mute_drift = (
        current_mute is not None
        and current_mute != expected_mute
    )
    return (
        current_db is not None
        and abs(expected_db - current_db) <= RECONCILE_DRIFT_DB
        and not mute_drift
    )


class VolumeReconciler:
    """The coordinator's 1 Hz Camilla backstop, with no cached volume intent."""

    def __init__(
        self,
        *,
        carrier: "CamillaCarrier",
        measurement: "MeasurementGate",
        graph_mutation_in_progress: Callable[[], bool | None],
        active_source: Callable[[], Awaitable[Source]],
        refresh: Callable[[], None],
        effective_level: Callable[[], int],
        mutation: Callable[[], AbstractAsyncContextManager[Any]],
        save_now: Callable[[float], None],
    ) -> None:
        self._carrier = carrier
        self._measurement = measurement
        self._graph_mutation_in_progress = graph_mutation_in_progress
        self._active_source = active_source
        self._refresh_from_disk = refresh
        self._effective_level = effective_level
        self._mutation = mutation
        self._save_now = save_now
        # Edge state: each condition is reported once per episode, not at 1 Hz.
        self._reconcile_deferred: str | None = None
        self._write_failures: int = 0
        self._graph_probe_failures: int = 0

    async def maybe_reconcile_camilla(self, source: Source | None = None) -> None:
        """Write `percent_to_db(listening_level)` back to Camilla when its
        fader has drifted from it.

        The normal write paths keep the two in sync; this repairs what some
        other writer or transient left behind.

        Gates (all must pass for a write to land):

        1. No measurement is active in this process: the measurement's ramp
           owns Camilla, and a write would clobber it.
        2. The active source is camilla-master. On a push-mode source Camilla
           is pinned at 0 dB and the source's slider carries the level.
        3. The drift exceeds RECONCILE_DRIFT_DB — a dead band around Camilla's
           jitter, the same in both directions: a dB gap is no evidence of an
           owner (ADR-0177).
        4. No DSP writer holds the graph-mutation lock (ADR-0213, ADR-0368).
           This defers a mute correction too: an unmute mid-swap is the loud
           write that the graph-swap bracket exists to prevent.
        5. jasper-control's measurement hold, the backstop to gate 1: while it
           is ``held`` no write lands; while it is ``unreadable`` only a louder
           write waits (ADR-0455).
        """
        # A tick that returns before the probes ends a deferral; a new reason
        # opens a new episode.
        deferred, self._reconcile_deferred = self._reconcile_deferred, None
        if not await self._preflight(source, deferred=deferred):
            return
        # The preflight spares a healthy 1 Hz tick the cross-daemon lease. A
        # candidate write re-reads every fact inside both leases: a command may
        # have landed while the preflight read was in flight.
        async with self._mutation():
            async with self._measurement.write_lock:
                await self._write_under_lease(deferred=deferred)

    async def _preflight(
        self, source: Source | None, *, deferred: str | None,
    ) -> bool:
        """Whether this tick has a write to attempt, asked with no lease held."""
        self._measurement.lapse_stranded()
        if self._measurement.active:
            return False
        # On every tick, push-mode sources too: a remote twist that landed via
        # jasper-control must reach the coordinator's cached level.
        self._refresh_from_disk()
        try:
            source = source if source is not None else await self._active_source()
        except Exception:  # noqa: BLE001
            return False
        if volume_mode(source) != VolumeMode.CAMILLA_MASTER:
            return False
        expected_level = self._effective_level()
        expected_db = percent_to_db(expected_level)
        expected_mute = main_mute_for_level(expected_level)
        current_db, current_mute = await self._carrier.read_volume_and_mute()
        # A measurement can start while the Camilla read is in flight.
        if self._measurement.active:
            return False
        if current_db is None:
            # Camilla restart blip; next tick retries.
            return False
        if converged(expected_db, expected_mute, current_db, current_mute):
            return False
        return not self._defer_for_dsp_writer(reported=deferred)

    async def _write_under_lease(self, *, deferred: str | None) -> None:
        """Re-read every fact the preflight read, then write; the caller holds
        the mutation lease and the measurement gate's write lock."""
        if self._measurement.active:
            return
        try:
            source = await self._active_source()
        except Exception:  # noqa: BLE001
            return
        if volume_mode(source) != VolumeMode.CAMILLA_MASTER:
            return
        self._refresh_from_disk()
        expected_level = self._effective_level()
        expected_db = percent_to_db(expected_level)
        expected_mute = main_mute_for_level(expected_level)
        current_db, current_mute = (
            await self._carrier.read_volume_and_mute()
        )
        if self._measurement.active or current_db is None:
            return
        drift = expected_db - current_db
        if converged(expected_db, expected_mute, current_db, current_mute):
            return
        louder = not expected_mute and (
            drift > RECONCILE_DRIFT_DB or current_mute is True
        )
        if await self._defer_for_measurement_hold(
            louder=louder, reported=deferred,
        ):
            return
        # Asked last, with no await before the write: a writer admitted while
        # the hold was being read still holds the write off.
        if self._defer_for_dsp_writer(reported=deferred):
            return
        try:
            ok = await self._carrier.write_db_with_mute(
                expected_db,
                context="reconcile",
            )
            failure: str | None = None if ok else "rejected"
        except Exception as e:  # noqa: BLE001
            failure = f"{type(e).__name__}: {e}"
        if failure is not None:
            # A Camilla that refuses writes refuses them at 1 Hz: report the
            # episode's open and close only.
            self._write_failures += 1
            if self._write_failures == 1:
                log_event(logger, "volume.reconcile_write_failed",
                          level=logging.WARNING, error=failure)
            return
        self._save_now(expected_db)
        if self._write_failures:
            log_event(logger, "volume.reconcile_write_recovered",
                      consecutive_failures=self._write_failures)
            self._write_failures = 0
        log_event(
            logger,
            "volume.reconciled",
            # `level` is a reserved log_event param, so the fields ride fields=.
            fields={
                "source": source.value,
                "level": f"{expected_level}%",
                "current_db": f"{current_db:.2f}",
                "expected_db": f"{expected_db:.2f}",
                "drift_db": f"{drift:+.2f}",
                "current_mute": (
                    "unknown"
                    if current_mute is None
                    else str(current_mute).lower()
                ),
                "expected_mute": str(expected_mute).lower(),
            },
        )

    def _defer_for_dsp_writer(self, *, reported: str | None) -> bool:
        """Stand this tick down while a DSP writer owns CamillaDSP's graph.

        A graph swap and the volume-floor audition take no claim that this
        coordinator's `VolumeOwner` can see, and may run in another process, so
        the writer lock answers (ADR-0213, ADR-0368). The audition holds it for
        up to 10 minutes.

        Fails open on no probe, an unreadable lock or a raising controller: the
        loud-direction correction is a safety backstop and must not go inert on
        an infrastructure problem (ADR-0177).
        """
        try:
            held = self._graph_mutation_in_progress()
        except Exception as e:  # noqa: BLE001
            self._graph_probe_failures += 1
            if self._graph_probe_failures == 1:
                log_event(logger, "volume.graph_probe_failed",
                          level=logging.WARNING,
                          error=f"{type(e).__name__}: {e}")
            return False
        if self._graph_probe_failures:
            log_event(logger, "volume.graph_probe_recovered",
                      consecutive_failures=self._graph_probe_failures)
            self._graph_probe_failures = 0
        if held is not True:
            return False
        return self._defer("dsp_writer_lock", reported)

    async def _defer_for_measurement_hold(
        self, *, louder: bool, reported: str | None,
    ) -> bool:
        """Stand a write down while jasper-control holds the fader.

        ``held``: the measurement owns the fader, its SPL stop and its own
        restore, so no write lands in either direction. ``unreadable``: only a
        louder write waits, so a daemon that is down never blocks a lowering
        (ADR-0368, ADR-0455).
        """
        hold = await read_fader_hold()
        if hold is None or (hold == "unreadable" and not louder):
            return False
        return self._defer("measurement_hold", reported, hold=hold)

    def _defer(self, reason: str, reported: str | None, **fields: str) -> bool:
        if reason != reported:
            log_event(
                logger, "volume.reconcile_deferred",
                fields={"reason": reason, **fields},
            )
        self._reconcile_deferred = reason
        return True

    @property
    def reconcile_deferred(self) -> bool:
        """Whether the last reconcile tick stood down for a DSP writer or a
        measurement."""
        return self._reconcile_deferred is not None
