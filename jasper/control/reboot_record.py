# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one reboot record: why the boot before this one ended (ADR-0487, decision 8).

A requester writes :data:`PENDING_PATH` just before it asks for a reboot or a
poweroff. At the next boot ``deploy/bin/jasper-bootloop-guard`` moves it to
:data:`LAST_BOOT_PATH` (tmpfs), so the record describes exactly one boot. A
boot that left no record (a start-limit reboot, a hardware-watchdog reset, an
ssh ``reboot``, power loss) reads as ``unknown``.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass

from jasper.platform.atomic_io import atomic_write_text, read_json_mapping
from jasper.platform.log_event import log_event
from jasper.platform.paths import resolve_state_path

logger = logging.getLogger(__name__)

#: Must equal ``REBOOT_RECORD``'s default in ``deploy/bin/jasper-bootloop-guard``.
PENDING_PATH = "/var/lib/jasper/reboot_record.json"
#: Must equal ``LAST_BOOT_FILE``'s default in ``deploy/bin/jasper-bootloop-guard``.
LAST_BOOT_PATH = "/run/jasper-bootloop-guard/last_boot.json"
_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"

CAUSE_SUPERVISOR = "supervisor"
CAUSE_REQUESTED = "requested"
CAUSE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LastBoot:
    cause: str
    detail: str | None = None
    at: float | None = None
    boot_id: str | None = None


def _pending_path() -> str:
    return str(resolve_state_path(None, "JASPER_REBOOT_RECORD", PENDING_PATH))


def _boot_id() -> str:
    try:
        with open(_BOOT_ID_PATH, encoding="ascii") as fh:
            return fh.read().strip() or CAUSE_UNKNOWN
    except OSError:
        return CAUSE_UNKNOWN


def write(cause: str, detail: str) -> None:
    """Record the cause of the reboot about to be requested. Never raises."""
    record = {"cause": cause, "detail": detail, "at": time.time(), "boot_id": _boot_id()}
    try:
        # Durable: a wedged box may never finish the clean shutdown that syncs.
        atomic_write_text(_pending_path(), json.dumps(record, sort_keys=True) + "\n", durable=True)
    except OSError as exc:
        log_event(logger, "reboot_record.write_failed", err=repr(exc), level=logging.WARNING)


def clear() -> None:
    """Withdraw the record of a reboot request that failed. Never raises."""
    try:
        os.unlink(_pending_path())
    except OSError:
        pass


def read_last_boot() -> LastBoot:
    """The record the boot-loop guard took over at this boot, else ``unknown``."""
    raw = read_json_mapping(resolve_state_path(None, "JASPER_LAST_BOOT_RECORD", LAST_BOOT_PATH))
    cause = None if raw is None else raw.get("cause")
    if raw is None or not isinstance(cause, str):
        return LastBoot(CAUSE_UNKNOWN)
    at = raw.get("at")
    return LastBoot(
        cause=cause,
        detail=str(raw["detail"]) if raw.get("detail") is not None else None,
        at=float(at) if isinstance(at, (int, float)) else None,
        boot_id=str(raw["boot_id"]) if raw.get("boot_id") is not None else None,
    )
