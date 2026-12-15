# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one reboot record: why the boot before this one ended (ADR-0487, decision 8).

A requester writes the pending record just before it asks for a reboot or a
poweroff, and removes it when the request fails. At its start in a later boot
jasper-control takes it over into the last-boot record, stamped with that
boot's id, so it is shown in exactly one boot. A boot that left no record (a
start-limit reboot, a hardware-watchdog reset, an ssh ``reboot``, power loss)
reads as ``unknown``.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from jasper.platform.atomic_io import atomic_write_text, read_json_mapping
from jasper.platform.boot_id import read_current_boot_id
from jasper.platform.log_event import log_event
from jasper.platform.paths import resolve_state_path

logger = logging.getLogger(__name__)

RECORD_DIR = "/var/lib/jasper"
PENDING_NAME = "reboot_record.json"
LAST_BOOT_NAME = "last_boot.json"
# Big-endian PM_RSTS word the Pi firmware leaves at boot; undecoded until one
# software reboot has been observed on this board.
_FIRMWARE_RSTS_PATH = "/proc/device-tree/chosen/bootloader/rsts"

CAUSE_SUPERVISOR = "supervisor"
CAUSE_REQUESTED = "requested"
CAUSE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LastBoot:
    cause: str
    detail: str | None = None
    at: float | None = None
    boot_id: str | None = None
    firmware_reset_status: str | None = None


def _path(name: str) -> Path:
    return resolve_state_path(None, "JASPER_REBOOT_RECORD_DIR", RECORD_DIR) / name


def _write(path: Path, record: dict) -> bool:
    # Not durable: an fsync on a stalled SD card would hold back the reboot it
    # announces; a clean reboot syncs, and a hung shutdown reads as unknown.
    try:
        atomic_write_text(path, json.dumps(record, sort_keys=True) + "\n")
    except OSError as exc:
        log_event(logger, "reboot_record.write_failed", path=path, err=repr(exc),
                  level=logging.WARNING)
        return False
    return True


def write(cause: str, detail: str | None) -> None:
    """Record the cause of the reboot about to be requested. Never raises."""
    _write(_path(PENDING_NAME), {
        "cause": cause, "detail": detail, "at": time.time(),
        "boot_id": read_current_boot_id(),
    })


def clear() -> None:
    """Withdraw the record of a reboot request that failed. Never raises."""
    try:
        os.unlink(_path(PENDING_NAME))
    except OSError:
        pass


def take_over() -> None:
    """At control start: a pending record from an earlier boot becomes this
    boot's last-boot record. A record from this boot stays pending."""
    pending = read_json_mapping(_path(PENDING_NAME))
    current = read_current_boot_id()
    if pending is None or not current or pending.get("boot_id") == current:
        return
    if _write(_path(LAST_BOOT_NAME), {**pending, "taken_by_boot": current}):
        clear()


def _firmware_reset_status() -> str | None:
    try:
        with open(resolve_state_path(None, "JASPER_FIRMWARE_RSTS", _FIRMWARE_RSTS_PATH), "rb") as fh:
            raw = fh.read(4)
    except OSError:
        return None
    return raw.hex() if len(raw) == 4 else None


def read_last_boot() -> LastBoot:
    """The record this boot took over, else ``unknown``."""
    rsts = _firmware_reset_status()
    raw = read_json_mapping(_path(LAST_BOOT_NAME))
    current = read_current_boot_id()
    if raw is None or not current or raw.get("taken_by_boot") != current:
        return LastBoot(CAUSE_UNKNOWN, firmware_reset_status=rsts)
    # Written only by write() above, so its fields are trusted.
    return LastBoot(raw["cause"], raw["detail"], raw["at"], raw["boot_id"],
                    firmware_reset_status=rsts)
