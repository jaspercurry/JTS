# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — memory domain: live headroom, pressure, audio-path
swap, and disk space. The installed memory settings (sysctls, MGLRU, zram
sizing, the memory cgroup) are rows of the drift table (``drift.py``)."""
from __future__ import annotations

from pathlib import Path
from jasper.platform.memory_policy import (
    DISK_FAIL_PERCENT,
    DISK_WARN_PERCENT,
    MEM_PSI_WARN_AVG60,
    disk_level,
    disk_usage,
    meminfo_kb,
    memory_headroom_level,
    memory_headroom_thresholds,
    memory_pressure,
    memory_pressure_level,
)
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import CheckResult

# Machine-stable codes naming which branch of a memory check produced a
# result (AGENTS.md: tests pin status + reason, never detail prose).
REASON_MEMORY_HEADROOM_UNREADABLE = "memory_headroom_unreadable"
REASON_MEMORY_HEADROOM_FAIL = "memory_headroom_critical"
REASON_MEMORY_HEADROOM_WARN = "memory_headroom_tight"

REASON_MEMORY_PRESSURE_NO_PSI = "memory_pressure_no_psi"
REASON_MEMORY_PRESSURE_HIGH = "memory_pressure_high"
REASON_MEMORY_PRESSURE_LOW = "memory_pressure_low"

REASON_AUDIO_SWAP_DETECTED = "audio_path_swap_detected"
REASON_AUDIO_PATH_SOME_NOT_RUNNING = "audio_path_some_not_running"
REASON_AUDIO_PATH_ALL_SWAP_FREE = "audio_path_all_swap_free"

REASON_DISK_NOT_POSIX = "disk_not_posix"
REASON_DISK_STATVFS_FAILED = "disk_statvfs_failed"
REASON_DISK_ZERO_SIZED = "disk_zero_sized_filesystem"
REASON_DISK_FULL = "disk_full"
REASON_DISK_NEAR_FULL = "disk_near_full"

# "memory-sample" keeps this off the wire while another check is holding a
# large transient allocation of its own. Today that is voice.py's
# check_provider_importable, whose import child costs ~70 MB of MemAvailable
# — enough to cross this check's 100 MB warn threshold on a 1 GB Pi and make
# the doctor report a shortage it caused. A future check that allocates on
# that scale should join the same lane.
@doctor_check(exclusive_group="memory-sample")
def check_memory_headroom() -> CheckResult:
    """Live memory pressure check: WARN if MemAvailable is so low that
    the next ad-hoc allocation will tip the box into zram-thrash.

    Thresholds are percentage-of-RAM with absolute MB floors, so this
    fires sanely on every Pi SKU (1 GB through 16 GB) without needing
    per-tier branching:
      warn if  available < max(100 MB, 10% of total)
      fail if  available < max(30 MB,  3% of total)

    On 1 GB:  warn at 100 MB, fail at 30 MB
    On 2 GB:  warn at 200 MB, fail at 60 MB
    On 8 GB:  warn at 800 MB, fail at 240 MB

    A PIO compile can consume ~250 MB of available memory in ~10 s;
    run this check before that allocation."""
    total_kb = evidence.mem_total_kb() or 0
    avail_kb = meminfo_kb("MemAvailable")  # live: inside the exclusive lane
    if avail_kb is None or total_kb == 0:
        return CheckResult(
            "memory headroom", "skipped", "couldn't read /proc/meminfo",
            reason=REASON_MEMORY_HEADROOM_UNREADABLE,
        )
    avail_mb = avail_kb // 1024
    total_mb = total_kb // 1024
    pct = (avail_kb * 100) // total_kb
    warn_mb, fail_mb = memory_headroom_thresholds(total_mb)
    level = memory_headroom_level(avail_mb, total_mb)
    if level == "fail":
        return CheckResult(
            "memory headroom", "fail",
            f"only {avail_mb} MB available ({pct}%) — OOM imminent "
            f"(fail threshold {fail_mb} MB)",
            reason=REASON_MEMORY_HEADROOM_FAIL,
        )
    if level == "warn":
        return CheckResult(
            "memory headroom", "warn",
            f"only {avail_mb} MB available ({pct}%) — tight "
            f"(warn threshold {warn_mb} MB)",
            reason=REASON_MEMORY_HEADROOM_WARN,
        )
    return CheckResult(
        "memory headroom", "ok",
        f"{avail_mb} MB available ({pct}%)",
    )


@doctor_check()
def check_memory_pressure() -> CheckResult:
    """Surface kernel memory-stall pressure, which MemAvailable does not show.

    ``check_memory_headroom`` measures how much room is left; PSI measures how
    much time the box already spends waiting on reclaim, swap-in, or page-cache
    thrash. The verdict is the LIVE 60-second average only. The OOM-kill count
    is cumulative since boot, so it rides in the detail and never latches the
    row into a permanent warn.
    """
    name = "memory pressure"
    pressure = memory_pressure()
    psi = pressure.psi_some_avg60
    kills = pressure.oom_kills
    since_boot = "" if not kills else f"; {kills} OOM kill(s) since boot"
    if psi is None:
        # A kill observed without PSI is still an observation, so it is `ok`
        # with the count and never `skipped` (jasper.platform.doctor_contract); the
        # /system tile draws the same line (sections.js: `cur.oom_kill > 0`).
        return CheckResult(
            name, "ok" if kills else "skipped",
            "kernel publishes no PSI (needs psi=1 on the cmdline and "
            f"CONFIG_PSI){since_boot}",
            reason=REASON_MEMORY_PRESSURE_NO_PSI,
        )
    if memory_pressure_level(psi) != "ok":
        return CheckResult(
            name, "warn",
            f"{psi:.1f}% of the last 60 s stalled on memory "
            f"(warn at {MEM_PSI_WARN_AVG60:.0f}%) — reclaim/zram thrash, not "
            f"just tight headroom{since_boot}",
            reason=REASON_MEMORY_PRESSURE_HIGH,
        )
    return CheckResult(
        name, "ok",
        f"{psi:.1f}% of the last 60 s stalled on memory{since_boot}",
        reason=REASON_MEMORY_PRESSURE_LOW,
    )

# Audio-path pages must stay out of zram: decompression jitter can exceed
# the ALSA buffer timing budget and distort playback. The check
# is permissive about small transient values (kernel sometimes evicts
# a few pages during process startup) but warns if any daemon has
# meaningful swap, which can disrupt audio timing.
_AUDIO_PATH_UNITS = (
    "jasper-fanin",
    "jasper-outputd",
    "jasper-camilla",
    "jasper-camilla-crossover",
    "jasper-aec-bridge",
    "jasper-snapclient",
    "jasper-snapserver",
    "shairport-sync",
    "librespot",
    "bluealsa-aplay",
)

def _audio_path_units() -> tuple[str, ...]:
    return _AUDIO_PATH_UNITS

# Threshold for "this daemon has meaningful pages in zram" — well above
# the small (<100 kB) transient that's normal at startup, well below
# the 42 MB observed on aec-bridge under memory pressure.
_AUDIO_VMSWAP_WARN_KB = 1024  # 1 MB

@doctor_check()
def check_audio_path_no_swap() -> CheckResult:
    """Verify audio-path daemons have ~0 pages in zram. If any are
    swapped meaningfully (>1 MB), it means either the slice's
    `MemorySwapMax=0` isn't enforcing (cgroup memory not enabled,
    Slice= not assigned, or daemon not in the slice) — OR pressure
    has already started evicting audio pages, in which case music
    quality is at risk."""
    swapped: list[str] = []
    missing: list[str] = []
    units = _audio_path_units()
    for unit in units:
        state = evidence.unit_state(f"{unit}.service")
        pid = state.get("main_pid", 0) if state else 0
        if not pid:
            missing.append(unit)
            continue
        try:
            status = Path(f"/proc/{pid}/status").read_text()
        except OSError:
            continue
        vmswap_kb = 0
        for line in status.split("\n"):
            if line.startswith("VmSwap:"):
                try:
                    vmswap_kb = int(line.split()[1])
                except (IndexError, ValueError):
                    pass
                break
        if vmswap_kb > _AUDIO_VMSWAP_WARN_KB:
            swapped.append(f"{unit}={vmswap_kb} kB")
    if swapped:
        return CheckResult(
            "audio path no-swap", "warn",
            "audio-path daemons with pages in zram: " +
            ", ".join(swapped) +
            ". Check Slice= and cgroup_enable=memory; music may glitch "
            "under load until restored.",
            reason=REASON_AUDIO_SWAP_DETECTED,
        )
    if missing:
        running = len(units) - len(missing)
        return CheckResult(
            "audio path no-swap", "ok",
            f"{running} audio daemons running, all swap-free; "
            f"{len(missing)} not running ({', '.join(missing)})",
            reason=REASON_AUDIO_PATH_SOME_NOT_RUNNING,
        )
    return CheckResult(
        "audio path no-swap", "ok",
        f"all {len(units)} audio-path daemons swap-free",
        reason=REASON_AUDIO_PATH_ALL_SWAP_FREE,
    )


# A full SD card can leave failed ext4 metadata writes vulnerable to a
# power cut. Fail takes precedence over warn so raising the warn threshold
# cannot suppress a full-disk failure.

_GIB = 1024 ** 3


@doctor_check()
def check_disk_space() -> CheckResult:
    """WARN/FAIL on root-filesystem fullness before writes start failing.

    A full root partition is the failure that turns a routine power-cut
    into ext4 corruption.

    Skips cleanly when the filesystem cannot be measured (non-POSIX dev
    host, zero-sized) — same skip-on-not-applicable posture as the /proc
    and /sys checks above. The path and the numbers are the only detail, so
    it is inherently secret-free."""
    path = "/"
    try:
        usage = disk_usage(path)
    except OSError as e:
        return CheckResult(
            "disk space", "warn",
            f"couldn't statvfs {path}: {e.__class__.__name__}",
            reason=REASON_DISK_STATVFS_FAILED,
        )
    if usage is None:
        return CheckResult(
            "disk space", "skipped", "os.statvfs unavailable — skipped (not POSIX?)",
            reason=REASON_DISK_NOT_POSIX,
        )
    if usage.total_bytes <= 0:
        return CheckResult(
            "disk space", "skipped", f"{path}: zero-sized",
            reason=REASON_DISK_ZERO_SIZED,
        )
    pct_used = int(usage.percent_used)
    warn_pct = DISK_WARN_PERCENT
    summary = f"{path}: {pct_used}% used, {usage.free_bytes / _GIB:.1f} GiB free"
    level = disk_level(pct_used)
    if level == "fail":
        return CheckResult(
            "disk space", "fail",
            summary + f" — {DISK_FAIL_PERCENT}%+ full; writes will start "
            "failing and an unclean power-cut risks ext4 corruption. Free "
            "space now (prune /var/lib/jasper/wake-events, old correction "
            "sessions, journal: `journalctl --vacuum-size=100M`).",
            reason=REASON_DISK_FULL,
        )
    if level == "warn":
        return CheckResult(
            "disk space", "warn",
            summary + f" — over {warn_pct}% warn threshold. "
            "Reclaim space before it fills.",
            reason=REASON_DISK_NEAR_FULL,
        )
    return CheckResult("disk space", "ok", summary)
