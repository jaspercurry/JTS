# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor check — installed-settings drift.

One table-driven row for the facts ``install.sh`` puts in place and the
kernel, systemd or the filesystem then reports back: unit directives and
enablement, vm sysctls, MGLRU, zram sizing, the memory cgroup boot argument,
journald persistence, and the state dir's group-write modes. A source names
every fact whose live value disagrees; the row is ``ok`` when none did, and
otherwise lists the drifted facts in ``evidence`` with a ``remedy``. Drift is
``warn`` unless a fact marks itself ``fail`` (ADR-0488 decision 8).

A fact that does not exist on this box is not drift and is not counted: a
profile that never installs a unit (a streambox omits the voice/AEC stack),
a kernel that does not expose a knob, and a host with no systemd all skip.

Rationale for the values lives with their owners: ``jasper/platform/_oom_adj.py``
(the OOM ladder, shared with install.sh) and ``jasper/platform/memory_policy.py``
(the zram target).
"""
from __future__ import annotations

import grp
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ...config import Config
from ...control.bootloop_guard_state import snapshot as _bootloop_guard_snapshot
from jasper.platform._oom_adj import EXPECTED as _EXPECTED_OOM_ADJ
from jasper.platform.memory_policy import (
    ZRAM_TARGET_PERCENT,
    ZRAM_WARN_PERCENT,
    zram_usage,
)
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import CheckResult, group_writable_dir, run

_LABEL = "installed settings"

# Machine-stable code naming the one branch that turns this check non-ok
# (AGENTS.md: tests pin status + reason, never detail prose).
REASON_SETTINGS_DRIFTED = "settings_drifted"

_INSTALL_FIX = "redeploy (bash scripts/deploy-to-pi.sh)"
_REBOOT_FIX = "reboot to apply the installed boot setting"
_RESTART_FIX = "`systemctl restart <unit>` to apply now"
_SYSCTL_FIX = "`sudo sysctl --system`"
_TMPFILES_FIX = "`sudo systemd-tmpfiles --create /etc/tmpfiles.d/jts-mglru.conf`"


@dataclass(frozen=True)
class DriftItem:
    """One setting whose live value disagrees with what was installed."""

    item: str
    got: str
    want: str
    fix: str
    status: str = "warn"


# systemd directives install.sh writes into the unit files, keyed by the
# property name `systemctl show` reports. Without the reboot ladder a box is
# back to Tier 5's "PID 1 alive but userspace dead" gap.
#
# jasper-camilla is the one unit off that ladder: restart-limit exhaustion
# runs a forensics/recovery oneshot instead, because its observed failure
# class is ALSA ownership churn where holder evidence matters and the Pi
# should stay reachable.
#
# StartLimitAction/OnFailure expectations are the shipped unit-file values,
# hand-copied; sourcing them from each unit's FragmentPath on the box is the
# intended replacement.
_UNIT_DIRECTIVES: dict[str, dict[str, str]] = {
    "OOMScoreAdjust": {u: str(v) for u, v in _EXPECTED_OOM_ADJ.items()},
    "StartLimitAction": {
        "jasper-outputd": "reboot",
        "jasper-camilla": "none",
        "jasper-aec-bridge": "reboot",
        "jasper-voice": "reboot",
        "jasper-control": "reboot",
        # R22 (#4416): the reboot-ladder unit test_bootloop_guard_script.py's
        # own grep for the shipped units already covers; this table just
        # hadn't caught up.
        "jasper-fanin": "reboot",
    },
    "OnFailure": {"jasper-camilla": "jasper-recover@jasper-camilla.service.service"},
}

# systemd reports OnFailure as a space-separated unit LIST, so its row is
# a membership test rather than equality.
_LIST_VALUED_DIRECTIVES = frozenset({"OnFailure"})

# Units install.sh enables, keyed to the UnitFileState it leaves them in.
# The recover timer is the Wi-Fi scan-suppression repair: disabled, a wedge
# after a network flap needs a power cycle.
_UNIT_ENABLEMENT: dict[str, str] = {"jasper-wifi-recover.timer": "enabled"}

_JTS_SYSCTL_CONF = Path("/etc/sysctl.d/99-jts-vm.conf")
_PROC_SYS_VM = Path("/proc/sys/vm")
_MGLRU_MIN_TTL = Path("/sys/kernel/mm/lru_gen/min_ttl_ms")
_MGLRU_TMPFILES_CONF = Path("/etc/tmpfiles.d/jts-mglru.conf")
# rpi-swap is a boot-time generator: its drop-in resizes zram0 at next boot.
_RPI_SWAP_CONF = Path("/etc/rpi/swap.conf")
_ZRAM_DROPIN = Path("/etc/rpi/swap.conf.d/50-jts.conf")
# Without the memory controller, MemorySwapMax=0 on jts-audio.slice and
# jts-mic.slice is a no-op; install.sh adds cgroup_enable=memory to cmdline.txt.
_CGROUP_CONTROLLERS = Path("/sys/fs/cgroup/cgroup.controllers")
# Persistent journald keeps a watchdog reset's previous-boot logs.
_SYSTEMD_RUN = Path("/run/systemd/system")
_JOURNALD_DROPIN = Path("/etc/systemd/journald.conf.d/50-jts-persistent-storage.conf")
_JOURNALD_SIZE_SUFFIX = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
# jasper-voice and jasper-mux co-own StateDirectory=jasper, so whichever
# restarts last re-chowns the tree; UMask=0007 plus the install heal keep
# these multi-writer files group-jasper and group-writable.
_SHARED_STATE_FILES = (
    "conversation_history.db", "timers.db", "wake-events/wake-events.sqlite3",
)
_GROUP_WRITABLE = "group jasper, group-writable"


def _mglru_installed_ms(text: str) -> str | None:
    """The ``min_ttl_ms`` argument off the conf's ``w-`` line, or None when
    the conf carries no such line — read fresh rather than hardcoded so a
    future retune of the knob needs one edit (the conf), not two."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[0] in ("w", "w-"):
            return parts[-1]
    return None


def _directive_value(directive: str, raw: str) -> str | None:
    """The live directive value in the table's shape, or None when systemd
    reported something this row cannot compare (so it is not drift)."""
    text = (raw or "").strip()
    if directive == "OOMScoreAdjust":
        # systemd reports 0 — its own default — when the directive is absent.
        try:
            return str(int(text or "0"))
        except ValueError:
            return None
    if directive == "StartLimitAction":
        return text.lower() or "none"
    return text or "none"


def _drift_installed_units(units: list[str]) -> set[str] | None:
    """Subset of ``units`` (bare drift-table names, no ``.service`` suffix)
    whose unit file is actually installed.

    "Installed" means ``LoadState`` is neither ``not-found`` (no unit
    file) nor ``masked`` (symlinked to /dev/null) — i.e. an effective
    unit file exists to carry a directive. A unit that exists but is
    broken (``error`` / ``bad-setting``) is intentionally KEPT so its
    drift still surfaces rather than being silently hidden.

    Returns ``None`` when the per-run unit-state evidence is unavailable
    (systemctl absent, or a dev host) — not "everything is installed":
    treating that as installed would read every unit's directive as its
    systemd default and fabricate drift on all of them. Callers fall
    through to their existing "skipped" path.

    Why: drift checks verify a PROPERTY of a unit. A unit a profile never
    installs — e.g. the voice/AEC stack on a streambox — has no property
    to drift, and ``systemctl show`` reports its directives as defaults,
    which would read as false drift. Callers filter their expected set to
    this set so the check stays correct on every install profile without
    hard-coding which units each tier runs.
    """
    installed: set[str] = set()
    for u in units:
        state = evidence.unit_state(f"{u}.service")
        if state is None:
            return None
        if state.get("load_state") not in ("not-found", "masked"):
            installed.add(u)
    return installed


def _bootloop_guarded_units() -> frozenset[str]:
    """Bare unit names the boot-loop guard has disarmed
    ``StartLimitAction=reboot`` for this boot, per its ``/run`` marker.

    Empty when the guard has not tripped or its marker is unavailable —
    ``StartLimitAction`` drift is then judged as usual. When tripped, the
    guard's own doctor row (``resilience.check_bootloop_guard``) already
    reports the condition, so this check must not double-report the
    runtime drop-in it wrote as drift.
    """
    snap = _bootloop_guard_snapshot()
    if not snap.get("tripped"):
        return frozenset()
    return frozenset(str(u).removesuffix(".service") for u in (snap.get("units") or []))


def _systemd_drift() -> tuple[list[DriftItem], int, list[str]]:
    """Unit-file directive drift, plus the OOM ladder as the kernel holds it.

    Both shapes are named because they need different remedies: a unit-file
    value that disagrees survives the next restart, while a live
    ``/proc/<pid>/oom_score_adj`` that disagrees under a correct unit file is
    a process started before that file landed.
    """
    table_units = sorted({u for row in _UNIT_DIRECTIVES.values() for u in row})
    installed = _drift_installed_units(table_units)
    if installed is None:
        return [], 0, ["systemctl unavailable"]
    guarded = _bootloop_guarded_units()

    drift: list[DriftItem] = []
    notes: list[str] = []
    checked = 0
    # Units whose OOMScoreAdjust unit-file value is right, so their live
    # value is worth reading. ssh is exempt: OpenSSH's privileged listener
    # keeps itself at -1000 whatever the unit says, while accepted sessions
    # inherit the unit's moderate value.
    live_want: dict[str, str] = {}
    for directive, expected in _UNIT_DIRECTIVES.items():
        units = [u for u in expected if u in installed]
        if not units:
            continue
        values = evidence.unit_property(
            directive, tuple(f"{u}.service" for u in units),
        )
        if values is None:
            notes.append(f"{directive} unreadable")
            continue
        for unit, raw in zip(units, values):
            if directive == "StartLimitAction" and unit in guarded:
                continue
            got = _directive_value(directive, raw)
            if got is None:
                notes.append(f"{unit} {directive} unparseable")
                continue
            want = expected[unit]
            checked += 1
            if directive in _LIST_VALUED_DIRECTIVES:
                matched = want in got.split()
            else:
                matched = got == want
            if not matched:
                drift.append(
                    DriftItem(f"{unit} {directive}", got, want, _INSTALL_FIX)
                )
            elif directive == "OOMScoreAdjust" and unit != "ssh":
                live_want[unit] = want

    if live_want:
        stopped = 0
        for unit in live_want:
            state = evidence.unit_state(f"{unit}.service")
            pid = state.get("main_pid", 0) if state else 0
            if not pid:
                stopped += 1
                continue
            try:
                got = Path(f"/proc/{pid}/oom_score_adj").read_text().strip()
            except OSError:
                continue
            checked += 1
            if got != live_want[unit]:
                drift.append(
                    DriftItem(
                        f"{unit} oom_score_adj (live)",
                        got,
                        live_want[unit],
                        _RESTART_FIX,
                    )
                )
        if stopped:
            notes.append(f"{stopped} unit(s) not running")
    return drift, checked, notes


def _sysctl_drift() -> tuple[list[DriftItem], int, list[str]]:
    """vm.* knobs: the installed conf is the expectation, /proc/sys the live
    value.

    Expected values are read from the conf rather than hardcoded because
    install.sh computes ``vm.min_free_kbytes`` per-Pi (2% of RAM), so the
    right target is hardware-specific. A value still wearing its
    ``__TEMPLATE__`` placeholder means install.sh's sed step failed and the
    kernel silently kept its own default.
    """
    try:
        text = _JTS_SYSCTL_CONF.read_text()
    except OSError:
        return (
            [DriftItem(str(_JTS_SYSCTL_CONF), "missing", "installed", _INSTALL_FIX)],
            1,
            [],
        )
    drift: list[DriftItem] = []
    checked = 0
    rows = 0
    for line in text.splitlines():
        key, sep, want = line.strip().partition("=")
        key, want = key.strip(), want.strip()
        if not sep or key.startswith("#") or not key.startswith("vm."):
            continue
        rows += 1
        if want.startswith("__") and want.endswith("__"):
            checked += 1
            drift.append(
                DriftItem(key, "unsubstituted placeholder", "a value", _INSTALL_FIX)
            )
            continue
        try:
            got = (_PROC_SYS_VM / key[len("vm."):]).read_text().strip()
        except OSError:
            continue  # this kernel does not expose the knob
        checked += 1
        if got != want:
            drift.append(DriftItem(key, got, want, _SYSCTL_FIX))
    if not rows:
        return (
            [DriftItem(str(_JTS_SYSCTL_CONF), "empty", "vm.* settings", _INSTALL_FIX)],
            1,
            [],
        )
    return drift, checked, []


def _mglru_drift() -> tuple[list[DriftItem], int, list[str]]:
    """MGLRU's ``min_ttl_ms``, installed via /etc/tmpfiles.d/jts-mglru.conf.

    Only the kernel default 0 is drift: the tmpfiles ``w-`` line silently
    no-ops on kernels without MGLRU (< 6.1), and any other non-zero value is
    an operator override this check must not fight. The expected value is
    read from the installed conf (the sysctl row's own pattern), not a
    hardcoded constant, so the two can't quietly diverge.
    """
    if not _MGLRU_MIN_TTL.exists():
        return [], 0, ["kernel lacks MGLRU"]
    try:
        got = _MGLRU_MIN_TTL.read_text().strip()
    except OSError:
        # Not drift: re-running tmpfiles cannot fix a knob we could not
        # read, so this must not carry that remedy.
        return [], 0, [f"{_MGLRU_MIN_TTL} unreadable"]
    if got != "0":
        return [], 1, []
    try:
        conf_text = _MGLRU_TMPFILES_CONF.read_text()
    except OSError:
        return [], 0, [f"{_MGLRU_TMPFILES_CONF} unreadable"]
    installed = _mglru_installed_ms(conf_text)
    if installed is None:
        return [], 0, [f"{_MGLRU_TMPFILES_CONF} has no min_ttl_ms line"]
    return (
        [DriftItem("vm.lru_gen.min_ttl_ms", got, installed, _TMPFILES_FIX)],
        1,
        [],
    )


def _unit_enablement_drift() -> tuple[list[DriftItem], int, list[str]]:
    """Units install.sh enables; a masked unit is drift, an absent one is not."""
    drift: list[DriftItem] = []
    notes: list[str] = []
    checked = 0
    for unit, want in _UNIT_ENABLEMENT.items():
        state = evidence.unit_state(unit)
        if state is None:
            notes.append(f"{unit} state unreadable")
            continue
        if state.get("load_state") == "not-found":
            continue
        checked += 1
        got = state.get("unit_file_state") or "unknown"
        if got != want:
            drift.append(DriftItem(f"{unit} UnitFileState", got, want, _INSTALL_FIX))
    return drift, checked, notes


def _zram_drift() -> tuple[list[DriftItem], int, list[str]]:
    """zram0 near ``ZRAM_TARGET_PERCENT`` of RAM, sized by the JTS rpi-swap
    drop-in. Oversized with the drop-in in place is a resize waiting for the
    next boot, not drift; oversized under another zram manager is not ours."""
    usage = zram_usage(total_kb=evidence.mem_total_kb() or 0)
    if usage is None or usage.disksize_bytes == 0 or usage.total_bytes == 0:
        return [], 0, ["no sized zram0"]
    if (
        usage.percent_of_ram <= ZRAM_WARN_PERCENT
        or not _RPI_SWAP_CONF.exists()
        or _ZRAM_DROPIN.exists()
    ):
        return [], 1, []
    return (
        [DriftItem(
            "zram0 size", f"{usage.percent_of_ram}% of RAM",
            f"{ZRAM_TARGET_PERCENT}% of RAM ({_ZRAM_DROPIN})", _INSTALL_FIX,
        )],
        1,
        [],
    )


def _cgroup_drift() -> tuple[list[DriftItem], int, list[str]]:
    try:
        controllers = _CGROUP_CONTROLLERS.read_text().split()
    except OSError:
        return [], 0, ["cgroup controllers unreadable"]
    if "memory" in controllers:
        return [], 1, []
    return (
        [DriftItem(
            "cgroup memory controller", "disabled", "enabled", _REBOOT_FIX,
            status="fail",
        )],
        1,
        [],
    )


def _parse_journald_size(raw: str | None) -> int | None:
    """A journald size token in bytes: a bare number or a base-1024 K/M/G/T
    suffix. None when empty, unparseable or negative."""
    raw = (raw or "").strip()
    if not raw:
        return None
    mult = _JOURNALD_SIZE_SUFFIX.get(raw[-1].upper())
    num = raw[:-1] if mult else raw
    try:
        value = float(num)
    except ValueError:
        return None
    return None if value < 0 else int(value * (mult or 1))


def _journald_setting_last_wins(text: str, key: str) -> str | None:
    """systemd's own rule: the last assignment across the merged config wins."""
    val: str | None = None
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in "#;":
            continue
        k, sep, v = s.partition("=")
        if sep and k.strip() == key:
            val = v.strip()
    return val


def _journald_effective_config() -> tuple[str | None, str | None]:
    """Effective ``(Storage, SystemMaxUse)`` after systemd's drop-in merge,
    or ``(None, None)`` when ``systemd-analyze`` cannot answer."""
    try:
        proc = run(
            ["systemd-analyze", "cat-config", "systemd/journald.conf"],
            timeout=10.0,
        )
    except (subprocess.SubprocessError, OSError):
        return None, None
    if proc.returncode != 0:
        return None, None
    text = proc.stdout or ""
    return (
        _journald_setting_last_wins(text, "Storage"),
        _journald_setting_last_wins(text, "SystemMaxUse"),
    )


def _journald_drift() -> tuple[list[DriftItem], int, list[str]]:
    """Storage=persistent, and a SystemMaxUse no lower than the JTS drop-in's
    (canonical config: deploy/journald/50-jts-persistent-storage.conf)."""
    if not _SYSTEMD_RUN.is_dir():
        return [], 0, ["no systemd"]
    storage, effective_cap = _journald_effective_config()
    try:
        installed_cap = _journald_setting_last_wins(
            _JOURNALD_DROPIN.read_text(), "SystemMaxUse",
        )
    except OSError:
        installed_cap = None
    if storage is not None and storage.lower() != "persistent":
        return [DriftItem("journald Storage", storage, "persistent", _INSTALL_FIX)], 1, []
    if storage is None and installed_cap is None:
        return (
            [DriftItem(str(_JOURNALD_DROPIN), "no SystemMaxUse", "installed", _INSTALL_FIX)],
            1,
            [],
        )
    got, want = _parse_journald_size(effective_cap), _parse_journald_size(installed_cap)
    if got is not None and want is not None and got < want:
        return (
            [DriftItem(
                "journald SystemMaxUse", str(effective_cap), str(installed_cap),
                _INSTALL_FIX,
            )],
            1,
            [],
        )
    return [], 1, []


def _state_dir_drift(
    usage_db: Path, volume_state_path: Path,
) -> tuple[list[DriftItem], int, list[str]]:
    """The state dir stays ``root:jasper 0770`` and its multi-writer files
    group-jasper and group-writable.

    No setgid is required on the dir: every writer declares ``Group=jasper``
    in its own unit. The doctor runs as root, so ``os.access`` cannot answer
    "writable by the daemons"; the mode and group are read instead."""
    state_dir = usage_db.parent
    try:
        st = state_dir.stat()
    except FileNotFoundError:
        return [DriftItem(str(state_dir), "missing", _GROUP_WRITABLE, _INSTALL_FIX)], 1, []
    except OSError as exc:
        return (
            [DriftItem(
                str(state_dir), f"stat failed: {exc.strerror}", _GROUP_WRITABLE,
                _INSTALL_FIX, status="fail",
            )],
            1,
            [],
        )
    drift: list[DriftItem] = []
    writable, group_name = group_writable_dir(
        st, expected_group="jasper", require_setgid=False,
    )
    if not writable:
        drift.append(DriftItem(
            str(state_dir), f"{group_name} {oct(st.st_mode & 0o7777)}",
            _GROUP_WRITABLE, _INSTALL_FIX, status="fail",
        ))
    checked = 1
    for path in (
        usage_db, *(state_dir / name for name in _SHARED_STATE_FILES), volume_state_path,
    ):
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            checked += 1
            drift.append(DriftItem(
                str(path), f"stat failed: {exc.strerror}", _GROUP_WRITABLE, _INSTALL_FIX,
            ))
            continue
        checked += 1
        try:
            group_name = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group_name = str(st.st_gid)
        if group_name != "jasper" or not st.st_mode & stat.S_IWGRP:
            drift.append(DriftItem(
                str(path), f"{group_name} {oct(st.st_mode & 0o777)}",
                _GROUP_WRITABLE, _INSTALL_FIX,
            ))
    return drift, checked, []


def _classify_drift(
    drift: list[DriftItem], checked: int, notes: list[str],
) -> CheckResult:
    evidence_fields: dict[str, str | int | float | bool | None] = {"checked": checked}
    if notes:
        evidence_fields["not_checked"] = ", ".join(notes)
    if not drift:
        return CheckResult(
            _LABEL, "ok", f"{checked} installed setting(s) match",
            evidence=evidence_fields,
        )
    for d in drift:
        evidence_fields[d.item] = f"{d.got} (want {d.want})"
    return CheckResult(
        _LABEL,
        "fail" if any(d.status == "fail" for d in drift) else "warn",
        f"{len(drift)} installed setting(s) drifted: "
        + ", ".join(d.item for d in drift),
        reason=REASON_SETTINGS_DRIFTED,
        evidence=evidence_fields,
        remedy=" / ".join(dict.fromkeys(d.fix for d in drift)),
    )


# Two probes here can each wait 10 s (systemd-analyze, the unit-state read).
@doctor_check(label=_LABEL, needs_cfg=True, timeout_s=25.0, probe=True)
def check_installed_settings_drift(cfg: Config) -> CheckResult:
    """Name every installed setting whose live value has drifted."""
    drift: list[DriftItem] = []
    notes: list[str] = []
    checked = 0
    for source in (
        _systemd_drift,
        _unit_enablement_drift,
        _sysctl_drift,
        _mglru_drift,
        _zram_drift,
        _cgroup_drift,
        _journald_drift,
        lambda: _state_dir_drift(Path(cfg.usage_db), Path(cfg.volume_state_path)),
    ):
        items, count, source_notes = source()
        drift.extend(items)
        checked += count
        notes.extend(source_notes)
    return _classify_drift(drift, checked, notes)
