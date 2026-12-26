# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared, dependency-free memory- and disk-pressure policy."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, NamedTuple


# Percent-used bands for the root filesystem. At FAIL, writes start failing and an
# unclean power-cut risks ext4 corruption.
DISK_WARN_PERCENT = 85
DISK_FAIL_PERCENT = 95

# Kernel pressure-stall information needs `psi=1` on the cmdline and CONFIG_PSI;
# without either the file is absent, which is "no reading", never a calm zero.
# "some avg60" is the share of the last 60 s in which at least one task stalled
# waiting on memory.
PROC_PRESSURE_MEMORY = "/proc/pressure/memory"
# Cumulative OOM kills since boot. Absent on kernels without the counter.
PROC_VMSTAT = "/proc/vmstat"
PROC_MEMINFO = "/proc/meminfo"
# Virtual (uncompressed) capacity of the zram swap device, in bytes.
ZRAM_DISKSIZE_PATH = "/sys/block/zram0/disksize"

# Percent "some avg60" at which memory stalls stop being noise on a 1 GB board, and
# past which the box waits more than it works.
MEM_PSI_WARN_AVG60 = 10.0
MEM_PSI_FAIL_AVG60 = 20.0

Level = Literal["ok", "warn", "fail"]

# zram virtual capacity as a percent of RAM. Must equal `RamMultiplier=0.5` in
# deploy/rpi-swap/50-jts.conf and the size in
# deploy/lib/install/memory-resilience.sh.
ZRAM_TARGET_PERCENT = 50
# Slack before the doctor calls a live zram device oversized: MemTotal sits a few
# percent below installed RAM and moves with the CMA/GPU split, so the live ratio
# never lands exactly on target. An rpi-swap 100%-of-RAM device is far past this.
ZRAM_OVERSIZE_MARGIN_PERCENT = 10
ZRAM_WARN_PERCENT = ZRAM_TARGET_PERCENT + ZRAM_OVERSIZE_MARGIN_PERCENT


def memory_headroom_thresholds(total_mb: int) -> tuple[int, int]:
    """The ``(warn_mb, fail_mb)`` MemAvailable floors: below ``max(100 MB, 10%)``
    and below ``max(30 MB, 3%)``, to fit every Pi memory tier."""
    return (
        max(100, total_mb * 10 // 100),
        max(30, total_mb * 3 // 100),
    )


def memory_headroom_level(available_mb: float, total_mb: int) -> Level:
    warn_mb, fail_mb = memory_headroom_thresholds(total_mb)
    if available_mb < fail_mb:
        return "fail"
    return "warn" if available_mb < warn_mb else "ok"


def memory_pressure_level(psi_some_avg60: float | None) -> Level:
    """No PSI reading is ``ok``: absence is not pressure."""
    if psi_some_avg60 is None or psi_some_avg60 < MEM_PSI_WARN_AVG60:
        return "ok"
    return "fail" if psi_some_avg60 >= MEM_PSI_FAIL_AVG60 else "warn"


def disk_level(percent_used: float) -> Level:
    if percent_used >= DISK_FAIL_PERCENT:
        return "fail"
    return "warn" if percent_used >= DISK_WARN_PERCENT else "ok"


class DiskUsage(NamedTuple):
    """Fullness of one mounted filesystem.

    ``free_bytes`` is statvfs ``f_bavail``, what a non-root daemon has, and
    ``percent_used`` follows it, so the reserved-blocks pool never reads as
    headroom. ``total_bytes == 0`` is a filesystem that reports no blocks.
    """

    path: str
    total_bytes: int
    free_bytes: int
    percent_used: float


def disk_usage(path: str = "/") -> DiskUsage | None:
    """``None`` where ``os.statvfs`` is absent. ``OSError`` propagates: an
    unreadable filesystem and a host that cannot measure one are different facts,
    and jasper-doctor reports them under different reason codes."""
    statvfs = getattr(os, "statvfs", None)
    if statvfs is None:
        return None
    st = statvfs(path)
    total = st.f_blocks * st.f_frsize
    if total <= 0:
        return DiskUsage(path, 0, 0, 0.0)
    free = st.f_bavail * st.f_frsize
    return DiskUsage(path, total, free, (total - free) * 100 / total)


class MemoryPressure(NamedTuple):
    """Memory-stall pressure. A field is ``None`` where this kernel publishes no
    such counter. ``oom_kills`` is cumulative since boot, so it is history, never
    the current verdict."""

    psi_some_avg60: float | None
    oom_kills: int | None


def memory_pressure(
    *,
    pressure_path: str = PROC_PRESSURE_MEMORY,
    vmstat_path: str = PROC_VMSTAT,
) -> MemoryPressure:
    """Read PSI and the OOM-kill counter. Never raises. The one reader for
    jasper-control's sampler and jasper-doctor (ADR-0233 rule 1)."""
    try:
        oom_kill = proc_fields(vmstat_path, "oom_kill").get("oom_kill")
    except OSError:
        oom_kill = None
    return MemoryPressure(_psi_some_avg60(pressure_path), oom_kill)


def _psi_some_avg60(path: str) -> float | None:
    """Line shape: ``some avg10=0.00 avg60=1.23 avg300=0.41 total=12345``."""
    try:
        with open(path) as f:
            for line in f:
                if not line.startswith("some "):
                    continue
                for field in line.split()[1:]:
                    key, _, value = field.partition("=")
                    if key == "avg60":
                        return float(value)
    except (OSError, ValueError):
        return None
    return None


def proc_fields(path: str, *names: str) -> dict[str, int]:
    """Every named field in a ``key: value`` / ``key value`` ``/proc`` file, in ONE
    pass (ADR-0233 rule 1).

    Raises ``OSError`` if the file cannot be read; the CALLER decides whether that
    fails soft or propagates (jasper-control's ``SystemSampler._read_meminfo`` must
    drop the whole tick rather than record a zero-filled sample). A field that is
    missing or not an int is absent from the returned dict.
    """
    wanted = set(names)
    out: dict[str, int] = {}
    with open(path) as f:
        for line in f:
            fields = line.split()
            if len(fields) < 2:
                continue
            key = fields[0].rstrip(":")
            if key not in wanted:
                continue
            try:
                out[key] = int(fields[1])
            except ValueError:
                continue
            if len(out) == len(wanted):
                break
    return out


def meminfo_fields(*names: str, path: str = PROC_MEMINFO) -> dict[str, int]:
    """Every named ``/proc/meminfo`` field, in KiB, via :func:`proc_fields`."""
    return proc_fields(path, *names)


def meminfo_kb(field: str, *, path: str = PROC_MEMINFO) -> int | None:
    """One ``/proc/meminfo`` field, in KiB, or ``None`` when it cannot be read."""
    try:
        return meminfo_fields(field, path=path).get(field)
    except OSError:
        return None


class ZramUsage(NamedTuple):
    """Virtual zram capacity against installed RAM.

    ``disksize_bytes == 0`` is a device not yet sized; ``total_bytes == 0`` is an
    unreadable MemTotal; either makes ``percent_of_ram`` 0. It floors to whole
    percent, the unit of :data:`ZRAM_WARN_PERCENT`.
    """

    disksize_bytes: int
    total_bytes: int
    percent_of_ram: int


def zram_usage(
    *,
    disksize_path: str = ZRAM_DISKSIZE_PATH,
    meminfo_path: str = PROC_MEMINFO,
    total_kb: int | None = None,
) -> ZramUsage | None:
    """``None`` where there is no zram0 device, which is not a fault. ``total_kb``
    lets a caller that already read ``MemTotal`` avoid a second read."""
    try:
        disksize = int(Path(disksize_path).read_text().strip())
    except (OSError, ValueError):
        return None
    if total_kb is None:
        total_kb = meminfo_kb("MemTotal", path=meminfo_path) or 0
    total = total_kb * 1024
    if disksize <= 0 or total <= 0:
        return ZramUsage(max(disksize, 0), total, 0)
    return ZramUsage(disksize, total, disksize * 100 // total)
