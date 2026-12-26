# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks for live host resources: memory headroom, pressure, audio-path
swap, disk space and the supply voltage. The installed memory settings are rows of the
drift table (``drift.py``)."""
from __future__ import annotations

import errno
import tempfile
import time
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
from ._shared import CheckResult, nested_dict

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
REASON_DISK_READ_ONLY = "disk_read_only"
REASON_DISK_STATVFS_FAILED = "disk_statvfs_failed"
REASON_DISK_ZERO_SIZED = "disk_zero_sized_filesystem"
REASON_DISK_FULL = "disk_full"
REASON_DISK_NEAR_FULL = "disk_near_full"

REASON_SNAPSHOT_UNAVAILABLE = "supply_voltage_snapshot_unavailable"
REASON_SUPPLY_VOLTAGE_SAMPLER_STALE = "supply_voltage_sampler_stale"
REASON_THROTTLED_BITS_UNREPORTED = "supply_voltage_throttled_bits_unreported"
REASON_UNDERVOLTAGE_NOW = "supply_voltage_undervoltage_now"
REASON_UNDERVOLTAGE_HISTORY = "supply_voltage_undervoltage_history"

# "memory-sample" keeps this apart from any check that holds a large transient
# allocation: voice.py's check_provider_importable child costs ~70 MB of MemAvailable,
# enough to cross this check's 100 MB warn threshold on a 1 GB Pi and make the doctor
# report a shortage it caused.
@doctor_check(exclusive_group="memory-sample")
def check_memory_headroom() -> CheckResult:
    """WARN when MemAvailable is so low that the next ad-hoc allocation tips the box into
    zram-thrash (a PIO compile can consume ~250 MB in ~10 s).

      warn if  available < max(100 MB, 10% of total)
      fail if  available < max(30 MB,  3% of total)"""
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
    """Kernel memory-stall pressure: how much time the box already spends waiting on
    reclaim, swap-in, or page-cache thrash, which MemAvailable does not show. The verdict
    is the LIVE 60-second average; the OOM-kill count is cumulative since boot, so it
    rides in the detail and never latches the row into a permanent warn.
    """
    name = "memory pressure"
    pressure = memory_pressure()
    psi = pressure.psi_some_avg60
    kills = pressure.oom_kills
    since_boot = "" if not kills else f"; {kills} OOM kill(s) since boot"
    if psi is None:
        # A kill observed without PSI is still an observation, so it is `ok` with the
        # count and never `skipped` (jasper.platform.doctor_contract).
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

# Audio-path pages must stay out of zram: decompression jitter can exceed the ALSA buffer
# timing budget and distort playback.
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

# Well above the small (<100 kB) transient that's normal at startup, well below the 42 MB
# observed on aec-bridge under memory pressure.
_AUDIO_VMSWAP_WARN_KB = 1024  # 1 MB

@doctor_check()
def check_audio_path_no_swap() -> CheckResult:
    """Audio-path daemons have ~0 pages in zram. More means the slice's
    `MemorySwapMax=0` isn't enforcing (cgroup memory not enabled, Slice= not assigned) or
    pressure is already evicting audio pages."""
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


# A full SD card can leave failed ext4 metadata writes vulnerable to a power cut. Fail
# takes precedence over warn, so raising the warn threshold cannot suppress it.

_GIB = 1024 ** 3
_STATE_DIR = "/var/lib/jasper"


def _write_refusal() -> str | None:
    """The error code when the card takes no write at all. A real write, because ext4
    goes read-only after an error without a sign in statvfs (Linux 6.6.57 and later)."""
    try:
        tempfile.TemporaryFile(dir=_STATE_DIR).close()
    except OSError as e:
        if e.errno in (errno.EROFS, errno.EIO):
            return errno.errorcode[e.errno]
    return None


@doctor_check()
def check_disk_space() -> CheckResult:
    """FAIL when the card takes no write, and WARN/FAIL on root-filesystem fullness before
    writes start failing. A filesystem that cannot be measured is skipped."""
    refusal = _write_refusal()
    if refusal is not None:
        return CheckResult(
            "disk space", "fail",
            f"{_STATE_DIR} takes no writes ({refusal}): no setting is saved. Restart the "
            "speaker, which checks the card; replace the card when this comes back.",
            reason=REASON_DISK_READ_ONLY,
        )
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


# vcgencmd get_throttled (Pi firmware): raw bit 0 = under-voltage now, raw bit 16 =
# under-voltage since boot. jasper.control.system_metrics._read_throttled() publishes
# throttled_now=raw & 0xF and throttled_history=(raw >> 16) & 0xF, so the published
# history's bit 0 is raw bit 16.
_UNDER_VOLTAGE_NOW_BIT = 0x1
_UNDER_VOLTAGE_HISTORY_BIT = 0x1


@doctor_check()
def check_supply_voltage() -> CheckResult:
    """The Pi firmware's under-voltage flags (`vcgencmd get_throttled`, read from
    jasper-control's poller). NOW fails; the since-boot history bit reports `ok`: it is
    latched until reboot, so it cannot be acted on."""
    name = "Supply voltage"
    current = evidence.system_metrics_current()
    if current is None:
        metrics = nested_dict(evidence.control_system_snapshot().payload, "metrics")
        sampled_at = metrics.get("last_sample_at") if metrics else None
        if metrics is not None:
            age = (
                "warming up" if sampled_at is None
                else f"{time.time() - sampled_at:.0f}s old"
            )
            return CheckResult(
                name, "warn", f"jasper-control sampler stale ({age})",
                reason=REASON_SUPPLY_VOLTAGE_SAMPLER_STALE,
            )
        return CheckResult(
            name, "skipped", "jasper-control /system/snapshot unavailable",
            reason=REASON_SNAPSHOT_UNAVAILABLE,
        )
    now_bits = current.get("throttled_now")
    history_bits = current.get("throttled_history")
    if not isinstance(now_bits, int) or not isinstance(history_bits, int):
        return CheckResult(
            name, "skipped", "throttled bits not reported",
            reason=REASON_THROTTLED_BITS_UNREPORTED,
        )
    if now_bits & _UNDER_VOLTAGE_NOW_BIT:
        return CheckResult(
            name, "fail",
            f"under-voltage NOW — throttled={hex(now_bits)}, bit 0 set. "
            "Bit 0 is the Pi firmware's under-voltage-detected flag "
            "(`vcgencmd get_throttled`). Check the power supply and cable.",
            reason=REASON_UNDERVOLTAGE_NOW,
        )
    if history_bits & _UNDER_VOLTAGE_HISTORY_BIT:
        return CheckResult(
            name, "ok",
            f"under-voltage occurred since boot — throttled_history="
            f"{hex(history_bits)}, bit 0 set (raw vcgencmd bit 16 — "
            "jasper-control publishes throttled_history pre-shifted). This "
            "is the Pi firmware's under-voltage-has-occurred flag "
            "(`vcgencmd get_throttled`); not active now, but the supply was "
            "marginal at some point since the last boot.",
            reason=REASON_UNDERVOLTAGE_HISTORY,
        )
    return CheckResult(
        name, "ok",
        f"no under-voltage flags (throttled_now={hex(now_bits)}, "
        f"throttled_history={hex(history_bits)})",
    )
