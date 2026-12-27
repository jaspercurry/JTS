# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The two drains of the session volume that run outside a measurement run."""

from __future__ import annotations

import concurrent.futures
import logging

from jasper.active_speaker.capture.session_volume import SessionVolumeRestoreResult, session_volume_plan
from jasper.active_speaker.capture.volume_claim import OwnerVolumeDoor, camilla_fader_reader
from jasper.active_speaker.refusals import CrossoverV2Refused
from jasper.camilla.client import primary_controller
from jasper.camilla.volume_owner import volume_owner
from jasper.platform.log_event import log_event

from .background_loop import run_async

logger = logging.getLogger(__name__)

# CamillaDSP set-and-confirm takes a few RPCs; bound each recovery drain.
_SESSION_VOLUME_DRAIN_TIMEOUT_S = 15.0


def _drain_door() -> OwnerVolumeDoor:
    """The door of both drains below: they hold no claim, so they need the restore leg only.

    **The capture-time hold keeps a RAW getter and must not be moved onto this door.**
    ``hold_measurement_volume`` is the #2925 tripwire: it reads the PHYSICAL fader per
    stimulus against the level the PLAN declares, not against a household level.
    """
    owner = volume_owner()
    if owner is None:
        # ``measurement_setup.main`` installs the owner before it serves: this is a
        # registration defect, and there is no second authority to fall back to.
        from jasper.active_speaker.refusals import (  # lazy: test boundary (tests/active_speaker/test_refusal_copy.py)
            REASON_INTERNAL_ERROR, REASON_REGISTRY,
        )

        log_event(logger, "correction.crossover_v2_volume_owner_absent", level=logging.CRITICAL, where="drain")
        raise CrossoverV2Refused(REASON_REGISTRY[REASON_INTERNAL_ERROR].message, code=REASON_INTERNAL_ERROR)
    return OwnerVolumeDoor(owner, read_fader=camilla_fader_reader(primary_controller), claim=None)


def drain_past_ceiling() -> bool:
    """Drain a session that has outlived its wall-clock ceiling, restoring the
    household volume; True iff one was drained.

    Invoked on the crossover status and envelope reads: ``stale_active`` is an
    in-memory check, so a healthy session pays nothing.

    **A LIVE session's claim outranks this drain, and that is not a failure.** This
    runs on the request thread while a level window may still hold the fader (a
    slow-but-alive positioner). The owner then RECORDS the household level behind
    that claim and lands it on release, so the drain answers ``DEFERRED``: nothing is
    latched and no recovery is offered. The caller's gate still hears that the
    ceiling expired.
    """
    plan = session_volume_plan()
    try:
        if not plan.stale_active():
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    try:
        if run_async(plan.enforce_ceiling(_drain_door()),
                     timeout=_SESSION_VOLUME_DRAIN_TIMEOUT_S) is SessionVolumeRestoreResult.DEFERRED:
            log_event(logger, "correction.crossover_v2_ceiling_enforce_deferred", level=logging.INFO)
    except (concurrent.futures.TimeoutError, OSError, RuntimeError, ValueError):
        log_event(logger, "correction.crossover_v2_ceiling_enforce_failed", level=logging.ERROR)
    return True


def needs_recovery() -> bool:
    """True when the plan holds a state :func:`recover` must drain: unresolved, or an
    active plan read back after a crash, which has no unresolved payload."""
    try:
        return bool(session_volume_plan().needs_recovery)
    except (OSError, RuntimeError, ValueError):
        return True  # fail-closed: an unreadable state still offers recovery


RECOVERY_DEFERRED = SessionVolumeRestoreResult.DEFERRED.value


def recover() -> tuple[bool, str]:
    """Drain the plan's unresolved or stale active state: ``(succeeded, result_value)``.

    **A deferral is not a recovery.** A live session's claim outranks this drain, so
    the household level is recorded, not restored: ``DEFERRED`` reports failure here,
    and the restore lands when that session finishes.
    """
    plan = session_volume_plan()
    try:
        result = run_async(
            plan.recover_unresolved(_drain_door()),
            timeout=_SESSION_VOLUME_DRAIN_TIMEOUT_S,
        )
    except concurrent.futures.TimeoutError:
        log_event(logger, "correction.crossover_v2_volume_recovery_timeout", level=logging.ERROR)
        result = SessionVolumeRestoreResult.FAILED
    succeeded = result not in (
        SessionVolumeRestoreResult.FAILED,
        SessionVolumeRestoreResult.DEFERRED,
    )
    return succeeded, getattr(result, "value", str(result))
