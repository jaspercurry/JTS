# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Prove that the main fader is at a measurement session's declared volume, or refuse."""

from __future__ import annotations

import logging

from jasper.camilla.volume_latch import READBACK_TOLERANCE_DB, GetMainVolumeDb, fader_matches, read_fader_db
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# Where a restore falls when it cannot confirm the exact original volume, dB: quiet, not loud.
EMERGENCY_MEASUREMENT_VOLUME_DB = -60.0


class MeasurementFaderDrift(RuntimeError):
    """The main fader is not at the declared volume (``observed_db`` ``None``: it could not be read).

    A REFUSAL, not a report: the excitation-safety ledger that admitted the program was computed against that volume.
    """

    def __init__(
        self,
        *,
        expected_db: float,
        observed_db: float | None,
        context: str = "",
    ) -> None:
        seen = "unreadable" if observed_db is None else f"{observed_db:.6f} dB"
        where = f" during {context}" if context else ""
        super().__init__(
            f"the main fader is not at the declared measurement volume{where}: "
            f"expected {float(expected_db):.6f} dB, read {seen}"
        )
        self.expected_db = float(expected_db)
        self.observed_db = None if observed_db is None else float(observed_db)
        self.context = context


async def hold_fader_at(
    expected_db: float,
    get_main_volume_db: GetMainVolumeDb,
    *,
    context: str = "",
) -> float:
    """Prove the fader is at ``expected_db`` and return the reading, or raise :class:`MeasurementFaderDrift`.

    It never writes: a repair here would be a second writer that moves the fader behind the session's back. Never gated
    on a diagnostics flag (ADR-0009).
    """

    target = float(expected_db)

    observed = await read_fader_db(get_main_volume_db)
    if observed is not None and fader_matches(
        observed, target
    ):
        # Without this line "the hold found the level" looks like "the hold never ran". One per capture.
        log_event(
            logger,
            "active_speaker.measurement_fader_drift",
            result="held",
            context=context,
            expected_db=f"{target:.6f}",
            observed_db=f"{observed:.6f}",
            delta_db=f"{observed - target:.6f}",
            tolerance_db=f"{READBACK_TOLERANCE_DB:.6f}",
        )
        return observed

    log_event(
        logger,
        "active_speaker.measurement_fader_drift",
        level=logging.WARNING,
        result="disagreed",
        context=context,
        expected_db=f"{target:.6f}",
        observed_db="" if observed is None else f"{observed:.6f}",
        delta_db="" if observed is None else f"{observed - target:.6f}",
        tolerance_db=f"{READBACK_TOLERANCE_DB:.6f}",
    )
    # The second chance for a raced round-trip, and the refusal must carry a reading that JTS took.
    proven = await read_fader_db(get_main_volume_db)
    if proven is None or not fader_matches(
        proven, target
    ):
        log_event(
            logger,
            "active_speaker.measurement_fader_drift",
            level=logging.ERROR,
            result="refused",
            context=context,
            expected_db=f"{target:.6f}",
            observed_db="" if proven is None else f"{proven:.6f}",
        )
        raise MeasurementFaderDrift(
            expected_db=target, observed_db=proven, context=context,
        )
    log_event(
        logger,
        "active_speaker.measurement_fader_drift",
        level=logging.WARNING,
        result="held",
        context=context,
        expected_db=f"{target:.6f}",
        observed_db=f"{proven:.6f}",
        reread="true",
    )
    return proven
