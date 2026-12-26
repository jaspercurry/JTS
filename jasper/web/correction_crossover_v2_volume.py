# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Crossover session volume and recovery."""

from __future__ import annotations

from jasper.active_speaker.crossover_v2.refusal_copy import CrossoverV2Refused
from jasper.active_speaker.crossover_v2.volume_claim import OwnerVolumeDoor, camilla_fader_reader


import concurrent.futures
import logging
import threading
from typing import TYPE_CHECKING, Any

from jasper.active_speaker.session_volume_plan import SessionVolumeRestoreResult
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.active_speaker.session_volume_plan import VolumeDoor

logger = logging.getLogger(__name__)

_volume_plan_lock = threading.Lock()
_volume_plan: Any = None


def session_volume_plan() -> Any:
    """The one durable-state-backed SessionVolumePlan this process owns."""
    global _volume_plan
    from jasper.active_speaker.session_volume_plan import (
        DEFAULT_SESSION_VOLUME_STATE_PATH,
        SessionVolumePlan,
    )

    with _volume_plan_lock:
        if _volume_plan is None:
            _volume_plan = SessionVolumePlan(
                state_path=DEFAULT_SESSION_VOLUME_STATE_PATH
            )
        return _volume_plan


def set_volume_plan_for_tests(plan: Any) -> None:
    global _volume_plan
    with _volume_plan_lock:
        _volume_plan = plan


# CamillaDSP set-and-confirm takes a few RPCs; bound each recovery drain.
_SESSION_VOLUME_DRAIN_TIMEOUT_S = 15.0


def _refuse_without_a_volume_owner(where: str) -> "CrossoverV2Refused":
    """The one refusal for a process with no fader owner.

    ``correction_setup.main`` installs an owner before serving, so a process without
    one is a REGISTRATION defect: there is no second authority to fall back to. The
    copy comes from the registry because the wizard's 500 arm renders an unmapped
    exception's own string, and internals are not household copy.
    """
    from jasper.active_speaker.crossover_v2.refusal_copy import (
        REASON_INTERNAL_ERROR,
        REASON_REGISTRY,
    )

    log_event(
        logger,
        "correction.crossover_v2_volume_owner_absent",
        level=logging.CRITICAL,
        where=where,
    )
    return CrossoverV2Refused(
        REASON_REGISTRY[REASON_INTERNAL_ERROR].message,
        code=REASON_INTERNAL_ERROR,
    )


def _volume_door(
    camilla_factory: Any, *, claim: Any = None, reason: str = "drain",
) -> "VolumeDoor":
    """The plan's one door for every path in this module that drains or opens. This
    module's fader authority is :class:`~jasper.camilla.volume_owner.VolumeOwner`.

    ``claim`` is ``None`` for the two OUT-OF-RUNNER drains (ceiling enforcement and
    unresolved recovery): no session exists then, so they need the restore leg only.

    **The capture-time hold keeps a RAW getter and must not be moved onto this
    door.** ``hold_measurement_volume`` is the #2925 tripwire: it reads the PHYSICAL
    fader per stimulus against the level the PLAN declares, not against a household
    level.
    """
    from jasper.camilla.volume_owner import volume_owner

    owner = volume_owner()
    if owner is None:
        raise _refuse_without_a_volume_owner(reason)
    return OwnerVolumeDoor(owner, read_fader=camilla_fader_reader(camilla_factory), claim=claim)


def enforce_session_volume_ceiling_if_stale(
    run_async: Any, camilla_factory: Any
) -> bool:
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
    result: Any = None
    try:
        result = run_async(
            plan.enforce_ceiling(_volume_door(camilla_factory)),
            timeout=_SESSION_VOLUME_DRAIN_TIMEOUT_S,
        )
    except (concurrent.futures.TimeoutError, OSError, RuntimeError, ValueError):
        log_event(
            logger,
            "correction.crossover_v2_ceiling_enforce_failed",
            level=logging.ERROR,
        )
    if result is SessionVolumeRestoreResult.DEFERRED:
        log_event(
            logger,
            "correction.crossover_v2_ceiling_enforce_deferred",
            level=logging.INFO,
        )
    return True


def v2_volume_recovery_active() -> bool:
    """True when the v2 session-volume plan holds a state the recover-volume endpoint
    must drain (unresolved, or a crash-hydrated active plan)."""
    try:
        return bool(session_volume_plan().needs_recovery)
    except (OSError, RuntimeError, ValueError):
        return True  # fail-closed: an unreadable state still offers recovery


RECOVERY_DEFERRED = SessionVolumeRestoreResult.DEFERRED.value


def recover_session_volume(
    run_async: Any, camilla_factory: Any
) -> tuple[bool, str]:
    """Drain the v2 plan's unresolved / stale-active state (the volume_recovery
    screen's ``recover_volume`` action). Returns ``(succeeded, result_value)``.

    **A deferral is not a recovery.** A live session's claim outranks this drain, so
    the household level is recorded, not restored: ``DEFERRED`` reports failure here,
    and the restore lands when that session finishes.
    """
    plan = session_volume_plan()
    try:
        result = run_async(
            plan.recover_unresolved(_volume_door(camilla_factory)),
            timeout=_SESSION_VOLUME_DRAIN_TIMEOUT_S,
        )
    except concurrent.futures.TimeoutError:
        log_event(
            logger,
            "correction.crossover_v2_volume_recovery_timeout",
            level=logging.ERROR,
        )
        result = SessionVolumeRestoreResult.FAILED
    succeeded = result not in (
        SessionVolumeRestoreResult.FAILED,
        SessionVolumeRestoreResult.DEFERRED,
    )
    return succeeded, getattr(result, "value", str(result))
