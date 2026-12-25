# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A correction measurement's hold on this process's fader.

``VolumeCoordinator`` owns one gate. MEASURE_PAUSE (jasper-voice) and the
test-lane lease (jasper-mux) raise it through ``note_measurement_active``; the
coordinator's level doors, its observations and its 1 Hz reconciler ask it.
Nothing here writes the fader.
"""
from __future__ import annotations

import asyncio
import logging

from jasper.platform.log_event import log_event
from jasper.measurement_window import voice_lease as voice_measurement
from jasper.camilla.volume_owner import VolumeClaimRefused

logger = logging.getLogger("jasper.volume_measurement_gate")


class MeasurementGate:
    """The measurement flag, when it was raised, and the reconcile write lock."""

    def __init__(self) -> None:
        # Gates mux's 1 Hz reconciler and slider observations, and the voice
        # tools' level doors (set/adjust/unmute), which reach the coordinator
        # in-process and so never pass jasper-control's measurement hold. No
        # writer may replace a ramp value with the persisted listening_level
        # mid-measurement. It is process-local, no cross-daemon Camilla lock,
        # and never blocks a user MUTE.
        self.active: bool = False
        # When the flag was raised: a missed lower must lapse rather than
        # refuse for the life of the process.
        self._active_at: float = 0.0
        self._lapse_logged: bool = False
        # Serializes the final reconciler write with the flag: raising it waits
        # for a write already started, and no new one may enter afterwards.
        self.write_lock = asyncio.Lock()

    def holds_fader(self) -> bool:
        """True while a live measurement owns the fader; False once it lapses.

        A pure predicate: clearing ``active`` here would let a volume write
        after the lapse un-pause the 1 Hz reconciler, which reads the raw flag,
        in the middle of a window that is merely renewing late. The reconciler
        clears it on its own tick (:meth:`lapse_stranded`).

        It lapses because ``note_measurement_active(False)`` is best-effort on
        the voice daemon's rollback path: past the deadline nothing is left to
        lower the flag. MEASUREMENT_AUTOCLEAR_SEC bounds its effect to one
        window instead of the life of the process.
        """
        if not self.active:
            return False
        held_for = voice_measurement.measurement_monotonic() - self._active_at
        if held_for < voice_measurement.MEASUREMENT_AUTOCLEAR_SEC:
            return True
        if not self._lapse_logged:
            self._lapse_logged = True
            log_event(
                logger,
                "volume.measurement_flag_expired",
                held_for_s=f"{held_for:.1f}",
                autoclear_s=f"{voice_measurement.MEASUREMENT_AUTOCLEAR_SEC:.1f}",
                level=logging.WARNING,
            )
        return False

    def lapse_stranded(self) -> None:
        """Clear a stranded flag, on the reconciler's OWN 1 Hz tick: the flag
        pauses that schedule, so it is the right clock and a volume write is
        not. No await between the read and the write, so a window renewing
        concurrently cannot have its fresh flag cleared.
        """
        if self.active and not self.holds_fader():
            self.active = False

    def refuse_level_write(self) -> None:
        """Refuse a level write while a measurement holds the fader.

        `jasper.tools.audio` calls these doors in-process, so jasper-control's
        measurement hold never sees the request. The measurement drives
        camilla's main_volume directly and never writes the persistence file:
        no persisted level says where the fader sits, and a write in EITHER
        direction can land a stimulus above the driver's declared cap. The
        exception becomes the tool's error, so the model says that the speaker
        is busy. MUTE stays open as the emergency door; unmute does not,
        because restoring the household level is a level write.
        """
        if self.holds_fader():
            raise VolumeClaimRefused(
                "a measurement is in progress and holds the volume"
            )

    async def note_active(self, active: bool) -> None:
        """Raise or lower the flag once no reconcile write is in flight."""
        async with self.write_lock:
            self.active = bool(active)
            if self.active:
                self._active_at = voice_measurement.measurement_monotonic()
                self._lapse_logged = False
