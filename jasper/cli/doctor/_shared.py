# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared primitives for the jasper-doctor check package.

``run`` is re-imported into the domain modules that call it, so a check resolves it in its
OWN namespace and a test patch must target that module, not this one."""
from __future__ import annotations

import grp
import os
import shlex
import stat as _stat
import subprocess
import time
from collections.abc import Iterable
from typing import Any
# Stdlib-only, so jasper-control can build contract rows without importing this package.
from jasper.platform.doctor_contract import (  # noqa: F401 — re-exported for the domain modules
    CHECK_STATUSES,
    CheckResult,
    REASON_CHECK_CRASHED,
    REASON_CHECK_TIMED_OUT,
    REASON_CONFIG_ERROR,
    REASON_DOCTOR_CRASHED,
    REASON_MODULE_IMPORT_FAILED,
    REASON_NOT_INSTALLED,
    check_row,
    summarize,
)
from jasper.identity.install_profile import is_streambox_install_profile, read_install_profile
from jasper.platform.secret_redaction import redact_secrets
from jasper.platform.service_units import unit_not_running

GREEN = "\033[32m"

RED = "\033[31m"

YELLOW = "\033[33m"

BOLD = "\033[1m"

DIM = "\033[2m"

RESET = "\033[0m"

_EXCEPTION_DETAIL_LIMIT = 240

def redacted_detail(text: str, *, literals: Iterable[str] = ()) -> str:
    """Redact + cap foreign text (an exception message, a child's output) for a doctor
    row. ``literals`` are secret values the caller holds that may appear in the text in a
    shape ``redact_secrets``'s patterns don't recognise.
    """
    text = redact_secrets(text, literals=literals)
    if len(text) > _EXCEPTION_DETAIL_LIMIT:
        text = text[: _EXCEPTION_DETAIL_LIMIT - 3] + "..."
    return text


def exception_detail(exc: BaseException, *, literals: Iterable[str] = ()) -> str:
    message = redacted_detail(str(exc), literals=literals)
    if not message:
        return type(exc).__name__
    return f"{type(exc).__name__}: {message}"

# systemd absent (a dev laptop, a container): nothing was observed.
REASON_SYSTEMCTL_UNAVAILABLE = "systemctl_unavailable"


def systemctl_unavailable_result(label: str) -> CheckResult:
    """The skip every caller reports when ``unit_state()`` or ``unit_states()`` returns
    ``None``."""
    return CheckResult(
        label, "skipped",
        "systemctl unavailable — skipped (not Linux?)",
        reason=REASON_SYSTEMCTL_UNAVAILABLE,
    )

# Shared by the audio-domain output-hardware-match check and the active-speaker
# runtime-graph check.
REASON_TOPOLOGY_UNREADABLE = "output_topology_unreadable"

# ADR-0217 streambox-awaiting-accessory state, shared by units.py and voice.py.
REASON_VOICE_UNIT_NOT_FULL_PROFILE = "voice_unit_not_full_profile"

REASON_CAMILLA_STATEFILE_UNREADABLE = "camilla_statefile_unreadable"
REASON_CAMILLA_CONFIG_NOT_READ = "camilla_config_not_read"


def camilla_config_not_read(label: str) -> CheckResult:
    """The skip of a row that judges the loaded CamillaDSP config when there
    is none to judge; ``check_camilla_volume_limit`` reports why."""
    return CheckResult(
        label, "skipped",
        "no CamillaDSP config could be read — see `CamillaDSP volume_limit`",
        reason=REASON_CAMILLA_CONFIG_NOT_READ,
    )


# Wall-clock before this reads as "the clock was not set yet": a Pi with no RTC stamps 1970
# until NTP lands.
_CLOCK_SET_EPOCH = 1577836800  # 2020-01-01T00:00:00Z


def parked_ago(parked_at: int | None, *, now: float | None = None) -> str:
    """How long ago a park record's epoch stamp was (jasper.platform.park_record)."""
    if parked_at is None:
        return "at an unrecorded time"
    if parked_at < _CLOCK_SET_EPOCH:
        return "with the clock unset at park time"
    age = (time.time() if now is None else now) - parked_at
    return f"{age:.0f}s ago"


def run(cmd: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

#: Frames an ALSA open-probe moves before it exits: `aplay -s` / `arecord -s` bounds the
#: probe by its OWN work, 100 ms at 48 kHz, so rc 0 means open → prepare → transfer → drain
#: all completed (~0.16 s on a Pi). Every probe's timeout is a BACKSTOP: a kill is a
#: FAILURE, since a probe that never finished proved nothing.
PROBE_FRAMES = "4800"

def parse_systemd_environment(text: str) -> dict[str, str]:
    """Parse ``systemctl show -p Environment`` output into key/value pairs."""
    text = text.strip()
    if text.startswith("Environment="):
        text = text[len("Environment="):]
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    env: dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            continue
        key, _, value = token.partition("=")
        env[key] = value.strip().strip('"').strip("'")
    return env


def group_writable_dir(
    st: os.stat_result, *, expected_group: str, require_setgid: bool = True
) -> tuple[bool, str]:
    """Whether a non-root process in group ``expected_group`` could create or replace
    entries in the directory behind stat result ``st``:

    - group-owned by ``expected_group``;
    - the group WRITE *and* SEARCH/execute bits (``0o030``): POSIX needs both to add or
      remove an entry;
    - (when ``require_setgid``) the setgid bit, so a subdirectory a ROOT-run process later
      creates here inherits ``expected_group`` instead of locking the non-root arm out.
      Pass ``require_setgid=False`` for a dir whose every writer declares its own
      ``Group=``.

    Returns ``(writable, resolved_group_name)``, the name falling back to the numeric gid.
    ``os.access(path, os.W_OK)`` cannot answer this: the callers run as root.
    """
    try:
        group_name = grp.getgrgid(st.st_gid).gr_name
    except (KeyError, OSError):
        group_name = str(st.st_gid)
    writable = group_name == expected_group and (st.st_mode & 0o030) == 0o030
    if require_setgid:
        writable = writable and bool(st.st_mode & _stat.S_ISGID)
    return writable, group_name

def install_profile_is_streambox() -> bool:
    """True on the streambox tier. An unparseable marker reads False, which keeps the
    louder full-speaker checks running."""
    try:
        return is_streambox_install_profile(read_install_profile())
    except (TypeError, ValueError, OSError):
        return False


# The household's per-source intent file is unreadable or malformed.
REASON_SOURCE_INTENT_INVALID = "source_intent_invalid"
# The household turned this source off, and that was observed.
REASON_SOURCE_OFF = "source_off"

REASON_PARKED_BONDED_FOLLOWER = "parked_bonded_follower"

# No usable microphone at all; the `microphone` row owns that verdict.
REASON_MIC_ABSENT_DEFERRED = "mic_absent_deferred"


def service_state_failure(
    label: str,
    unit: str,
    *,
    missing: str,
    not_enabled: str,
    inactive: str,
) -> CheckResult | None:
    """The systemd verdict for a MANDATORY audio-path unit (jasper-fanin, jasper-camilla,
    jasper-outputd): the actionable failure, or ``None`` when it is installed, enabled and
    active. All three carry an ``[Install]`` section, so anything other than
    ``enabled``/``enabled-runtime`` means the unit will not come up on its own."""
    from ._evidence import evidence  # lazy: _evidence imports _shared

    state = evidence.unit_state(unit)
    if state is None:
        return systemctl_unavailable_result(label)
    silent = silence_unobserved()
    code = unit_not_running(state)
    if code == "missing":
        return CheckResult(
            label, "fail",
            f"{unit} is not installed. Re-run install.sh.",
            reason=missing, speaker_silent=silent,
        )
    if code == "not_enabled":
        enabled = state.get("unit_file_state")
        return CheckResult(
            label, "fail",
            f"{unit} is {enabled or 'unknown'}; it is mandatory. Run: "
            f"sudo systemctl enable --now {unit}",
            reason=not_enabled, speaker_silent=silent,
        )
    if code is not None:
        active = state.get("active_state")
        return CheckResult(
            label, "fail",
            f"{unit} is enabled but state={active or 'unknown'}. "
            f"Check: journalctl -u {unit}",
            reason=inactive, speaker_silent=silent,
        )
    return None


def parked_follower_result(label: str) -> CheckResult | None:
    """The `ok` row a liveness check returns while this speaker is parked as a bonded
    follower, or None: the parked state is intended and was observed."""
    from ._evidence import evidence  # lazy: _evidence imports _shared

    if not evidence.parked_bonded_follower():
        return None
    return CheckResult(
        label, "ok",
        "parked (bonded follower) — the dumb-follower profile stops this "
        "while paired; the pair leader owns playback + the mic",
        reason=REASON_PARKED_BONDED_FOLLOWER,
    )


def nested_dict(payload: Any, *keys: str) -> dict[str, Any] | None:
    """Drill a nested dict out of a payload along ``keys``, fail-soft to None on any shape
    mismatch."""
    for key in keys:
        payload = payload.get(key) if isinstance(payload, dict) else None
    return payload if isinstance(payload, dict) else None


def _control_audio_health() -> dict[str, Any]:
    from ._evidence import evidence  # lazy: _evidence imports _shared

    return nested_dict(
        evidence.control_system_snapshot().payload, "audio_health",
    ) or {}


def _signal_path_silent(audio_health: dict[str, Any]) -> bool | None:
    """Control's published silence verdict (ADR-0270 rule 3); ``None`` when it judged
    nothing or published no flag."""
    silent = (nested_dict(audio_health, "signal_path") or {}).get("silent")
    return silent if isinstance(silent, bool) else None


def control_signal_path() -> dict[str, Any]:
    """jasper-control's published ``audio_health.signal_path`` block, or ``{}`` when
    control is unreachable. The sampler's stale override publishes it with no ``code``."""
    return nested_dict(_control_audio_health(), "signal_path") or {}


def speaker_silence_code() -> str:
    """The signal-path code proving the speaker emits nothing, or ``""``: the same verdict
    the /system dashboard headline renders."""
    audio_health = _control_audio_health()
    if _signal_path_silent(audio_health) is not True:
        return ""
    code = (nested_dict(audio_health, "signal_path") or {}).get("code")
    return code if isinstance(code, str) else ""


def silence_unobserved() -> bool:
    """True when jasper-control published no usable verdict either way, so a doctor row
    that directly observed a down audio-path daemon is the only evidence of silence.

    The sampler's warmup window counts: the stopped-DSP and `output_deaf` detectors are
    gated off under it, so control reports a healthy path for a box that emits nothing.
    """
    audio_health = _control_audio_health()
    sampler = nested_dict(audio_health, "technical", "sampler") or {}
    if sampler.get("warmup_active") is True:
        return True
    return _signal_path_silent(audio_health) is None
