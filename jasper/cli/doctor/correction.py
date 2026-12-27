# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — correction domain."""
from __future__ import annotations

import datetime
import itertools
import json
import os
import re
import subprocess
from pathlib import Path
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    CheckResult,
    camilla_config_not_read,
    group_writable_dir,
    run,
    systemctl_unavailable_result,
)
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR, camilla_statefile
from jasper.active_speaker.graph.proof.loaded_graph import (
    classify_camilla_config_text,
    read_camilla_statefile_config_path,
)
from jasper.active_speaker.capture.session_volume import (
    DEFAULT_SESSION_VOLUME_STATE_PATH,
    MAX_WALL_CLOCK_CEILING_S,
    SessionVolumePlan,
)
from jasper.identity.reader import CROSSOVER_PAGE_PATH, speaker_url
from jasper.measurement_window.hold import MEASUREMENT_HOLD_TTL_SEC
from ...platform.systemd import DEFERRED_EXIT_LOG_PERIOD_SEC

REASON_WEB_SOCKET_INACTIVE = "correction_web_socket_inactive"
REASON_WEB_INACTIVE = "correction_web_inactive"

REASON_IDLE_HOLDS_SERVICE_INACTIVE = "idle_holds_service_inactive"
REASON_IDLE_HOLDS_JOURNAL_UNAVAILABLE = "idle_holds_journal_unavailable"
REASON_IDLE_HOLDS_JOURNAL_UNREADABLE = "idle_holds_journal_unreadable"
REASON_IDLE_HOLDS_NONE = "idle_holds_none"
REASON_IDLE_HOLD_LEAKED = "idle_hold_leaked"

REASON_STATE_DIRS_NOT_DIRECTORIES = "state_dirs_not_directories"
REASON_STATE_DIRS_NOT_WRITABLE = "state_dirs_not_writable"
REASON_STATE_DIRS_MISSING = "state_dirs_missing"

REASON_UPLOADED_CALIBRATION_SIGN_REVIEW = "uploaded_calibration_sign_review"

REASON_CURRENT_CONFIG_FLAT_BASE = "current_config_flat_base"
REASON_CURRENT_CONFIG_MANAGED = "current_config_managed"
REASON_CURRENT_CONFIG_UNCLASSIFIED = "current_config_unclassified"
REASON_CURRENT_CONFIG_ROOM_CORRECTION = "current_config_room_correction"

REASON_MEASUREMENT_HOLD_CONTROL_UNREACHABLE = "measurement_hold_control_unreachable"
REASON_MEASUREMENT_HOLD_ACTIVE = "measurement_hold_active"
REASON_MEASUREMENT_HOLD_AGE_UNREADABLE = "measurement_hold_age_unreadable"
REASON_MEASUREMENT_HOLD_STUCK = "measurement_hold_stuck"

REASON_SESSION_VOLUME_UNRESOLVED = "session_volume_unresolved"
REASON_SESSION_VOLUME_STALE_ACTIVE = "session_volume_stale_active"
REASON_SESSION_VOLUME_ACTIVE_NO_OWNER = "session_volume_active_no_owner"


def _correction_root() -> Path:
    return Path(
        os.environ.get("JASPER_CORRECTION_ROOT", "/var/lib/jasper/correction")
    )

@doctor_check()
def check_correction_web_service() -> CheckResult:
    """The /sound/ measurement service is socket-activated: it is expected to be
    inactive after its idle timeout, and the socket must stay active."""
    socket_raw = evidence.unit_state("jasper-correction-web.socket")
    service_raw = evidence.unit_state("jasper-correction-web.service")
    if socket_raw is None or service_raw is None:
        return systemctl_unavailable_result("correction web")
    socket_state = socket_raw.get("active_state") or ""
    service_state = service_raw.get("active_state") or ""
    if socket_state == "active":
        return CheckResult(
            "correction web", "ok",
            f"socket active; service={service_state or 'unknown'}",
        )
    if service_state == "active":
        return CheckResult(
            "correction web", "warn",
            "service active but socket inactive — current session may work, "
            "but the /sound/ measurement pages will not restart after idle exit",
            reason=REASON_WEB_SOCKET_INACTIVE,
        )
    return CheckResult(
        "correction web", "warn",
        f"socket={socket_state or 'unknown'}, service={service_state or 'unknown'}. "
        "Run `sudo systemctl enable --now jasper-correction-web.socket` "
        "or redeploy.",
        reason=REASON_WEB_INACTIVE,
    )

# One line from platform/systemd.py's _log_deferred_exit:
# "event=systemd.idle_exit_deferred active=2 idle_s=7530 busy_for_s=7530
# threshold_s=600 holds=capture:crossover_v2:session". Captures (busy_for_s, holds).
# The holds alternative tries a logfmt-quoted value first: log_event quotes any value
# containing a space, and `_unquote_logfmt_value` reverses that.
_DEFERRED_HOLD_RE = re.compile(
    r'event=systemd\.idle_exit_deferred\b.*\bbusy_for_s=(\d+)\b.*'
    r'\bholds=("(?:[^"\\]|\\.)*"|\S+)'
)

_CORRECTION_WEB_UNIT = "jasper-correction-web.service"


def _unquote_logfmt_value(raw: str) -> str:
    """Reverse ``log_event``'s logfmt quoting for one captured field value. The escapes
    ``_escape_logfmt_text`` emits are also valid JSON string syntax, so ``json.loads``
    decodes them."""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _latest_deferred_hold(journal_text: str) -> tuple[str, str] | None:
    """``(busy_for_s, holds)`` from the LAST deferred-exit line, if any: journalctl
    returns oldest-first, and a resolved older leak must not outrank a newer one."""
    latest: tuple[str, str] | None = None
    for line in journal_text.splitlines():
        if "event=systemd.idle_exit_deferred" not in line:
            continue
        match = _DEFERRED_HOLD_RE.search(line)
        if match is not None:
            latest = (match.group(1), _unquote_logfmt_value(match.group(2)))
    return latest


@doctor_check(probe=True)
def check_correction_idle_exit_holds() -> CheckResult:
    """A leaked idle-exit hold must be visible here, not only in the journal.

    ``platform/systemd.py`` escalates its ``systemd.idle_exit_deferred`` event to
    WARNING past ``HOLD_LEAK_WARN_AFTER_SEC``; this reads that escalation back, for
    ``jasper-correction-web.service`` only. Read-only: nothing may release a hold out
    from under a possibly-still-mutating measurement
    (``web.background_loop.run_async``'s fail-closed invariant).
    """
    label = "correction idle-exit holds"
    active = evidence.unit_active(_CORRECTION_WEB_UNIT)
    if active is None:
        return systemctl_unavailable_result(label)
    if not active:
        return CheckResult(
            label, "skipped", f"{_CORRECTION_WEB_UNIT} not running",
            reason=REASON_IDLE_HOLDS_SERVICE_INACTIVE,
        )

    # The line repeats at most every DEFERRED_EXIT_LOG_PERIOD_SEC while the condition
    # holds, so double that spans one repeat without a long-resolved leak.
    since = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=DEFERRED_EXIT_LOG_PERIOD_SEC * 2)
    )
    try:
        journal = run(
            ["journalctl", "-u", _CORRECTION_WEB_UNIT, "-p", "warning",
             "--since", since.strftime("%Y-%m-%d %H:%M:%S UTC"),
             "--no-pager", "--output=cat"],
            timeout=5.0,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError) as e:
        return CheckResult(
            label, "skipped",
            f"journalctl unavailable ({type(e).__name__}: {e})",
            reason=REASON_IDLE_HOLDS_JOURNAL_UNAVAILABLE,
        )
    if journal.returncode != 0:
        return CheckResult(
            label, "skipped",
            f"could not read journal (rc={journal.returncode}: "
            f"{journal.stderr.strip()})",
            reason=REASON_IDLE_HOLDS_JOURNAL_UNREADABLE,
        )

    latest = _latest_deferred_hold(journal.stdout)
    if latest is None:
        return CheckResult(
            label, "ok", "no long-outstanding holds observed",
            reason=REASON_IDLE_HOLDS_NONE,
        )
    busy_for, holds = latest
    return CheckResult(
        label, "warn",
        f"busy {busy_for}s with holds outstanding ({holds}) — the wizard "
        f"cannot idle-exit; see `journalctl -u {_CORRECTION_WEB_UNIT} | grep "
        "event=systemd.idle_exit_deferred`",
        reason=REASON_IDLE_HOLD_LEAKED,
    )


# jasper-correction-web and jasper-web both run as this user. Named so a writability
# failure tells the operator WHO is locked out.
_CORRECTION_SERVICE_USER = "jasper-web"


def _not_writable_by_group(
    paths: list[Path], *, expected_group: str = "jasper"
) -> list[str]:
    """Which of ``paths`` (existing directories) a non-root, ``expected_group``-member
    service user could NOT write into, by ``_shared.group_writable_dir``.
    ``os.access`` cannot answer this: jasper-doctor runs as root."""
    not_writable: list[str] = []
    for p in paths:
        try:
            st = p.stat()
        except OSError:
            continue
        writable, _ = group_writable_dir(st, expected_group=expected_group)
        if not writable:
            not_writable.append(str(p))
    return not_writable


# A guard against an unbounded walk: a household's uploads are a handful.
_UPLOADED_CALIBRATION_SIGN_SCAN_CAP = 5_000


def _uploaded_calibrations_needing_sign_review() -> list[str]:
    """Uploaded mic calibrations still claiming the "correction" convention.

    A calibration file states the microphone's RESPONSE and JTS negates it. An UPLOADED
    record carries the household's own declaration about a file JTS never saw, so it is
    surfaced for review and never flipped silently.
    """
    from jasper.audio_measurement.mic import calibration
    from jasper.audio_measurement.mic.identity import DEFAULT_SIGN_CONVENTION

    root = calibration.configured_calibration_root()
    flagged: list[str] = []
    paths = sorted(
        itertools.islice(
            root.glob("*/*/*.json"), _UPLOADED_CALIBRATION_SIGN_SCAN_CAP,
        )
    )
    for path in paths:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("provider") or "") != "manual_upload":
            continue
        if data.get("sign_convention") != DEFAULT_SIGN_CONVENTION:
            flagged.append(str(data.get("label") or data.get("calibration_id") or "?"))
    return flagged


@doctor_check()
def check_correction_state_dirs() -> CheckResult:
    root = _correction_root()
    expected = [
        root,
        root / "calibration_mics",
        root / "tones",
    ]
    missing = [str(p) for p in expected if not p.exists()]
    not_dirs = [str(p) for p in expected if p.exists() and not p.is_dir()]
    not_writable = _not_writable_by_group([p for p in expected if p.is_dir()])
    if not_dirs:
        return CheckResult(
            "correction state dirs", "warn",
            "expected directories but found files: " + ", ".join(not_dirs),
            reason=REASON_STATE_DIRS_NOT_DIRECTORIES,
        )
    if not_writable:
        return CheckResult(
            "correction state dirs", "warn",
            f"not writable by {_CORRECTION_SERVICE_USER}: " + ", ".join(not_writable),
            reason=REASON_STATE_DIRS_NOT_WRITABLE,
        )
    if missing:
        return CheckResult(
            "correction state dirs", "warn",
            "missing: " + ", ".join(missing) + " — redeploy to create them",
            reason=REASON_STATE_DIRS_MISSING,
        )
    flagged = _uploaded_calibrations_needing_sign_review()
    if not flagged:
        return CheckResult("correction state dirs", "ok", str(root))
    return CheckResult(
        "correction state dirs", "ok",
        f"{root}; {len(flagged)} uploaded calibration(s) stored as a "
        "correction to add: "
        + ", ".join(flagged[:3])
        + (" …" if len(flagged) > 3 else "")
        + " — re-upload them with the response convention; files from the "
        "REW ecosystem (miniDSP, Dayton, Cross-Spectrum) are response curves",
        reason=REASON_UPLOADED_CALIBRATION_SIGN_REVIEW,
    )

def active_camilla_config_path() -> tuple[Path, str | None]:
    """Which statefile this box means, and the config it names (or ``None``). The path
    is returned too so callers can name it when the parse fails."""

    statefile = camilla_statefile()
    return statefile, read_camilla_statefile_config_path(statefile)


@doctor_check(needs=("check_camilla_volume_limit",))
def check_correction_current_config() -> CheckResult:
    from jasper.active_speaker.graph.emit.flat import (
        extract_room_peqs_from_config_text,
        is_base_config,
        is_jts_generated_config,
    )

    config_path = evidence.camilla_config_path()
    text = evidence.camilla_config_text()
    if config_path is None or text is None:
        return camilla_config_not_read("current correction")
    path = Path(config_path)
    if is_base_config(path):
        return CheckResult(
            "current correction", "ok", "flat base config",
            reason=REASON_CURRENT_CONFIG_FLAT_BASE,
        )
    summary = classify_camilla_config_text(text)
    # Provenance is a JTS name in the canonical config dir, a `# Source:` marker naming
    # a JTS emitter, or the active-split structure: a CamillaDSP round-trip strips the
    # marker, and an active-speaker graph is named for its role. A playback device JTS
    # also uses is NOT provenance: an operator config can name the same ring.
    if not (
        is_jts_generated_config(path, config_dir=CANONICAL_CAMILLA_CONFIG_DIR)
        or str(summary["source"] or "").startswith("jasper.")
        or summary["classification"] == "active_startup_candidate"
    ):
        return CheckResult(
            "current correction", "warn",
            f"custom/non-JTS config loaded: {config_path}; "
            "JTS cannot classify this config.",
            reason=REASON_CURRENT_CONFIG_UNCLASSIFIED,
        )
    peqs = extract_room_peqs_from_config_text(text)
    if peqs:
        return CheckResult(
            "current correction", "ok",
            f"room correction applied: peqs={len(peqs)} ({config_path})",
            reason=REASON_CURRENT_CONFIG_ROOM_CORRECTION,
        )
    return CheckResult(
        "current correction", "ok",
        f"JTS-generated config with no room correction ({config_path})",
        reason=REASON_CURRENT_CONFIG_MANAGED,
    )


@doctor_check()
def check_measurement_hold() -> CheckResult:
    """A measurement hold that never lapses must be visible here.

    A crashed holder recovers on ``MEASUREMENT_HOLD_TTL_SEC``. What the TTL cannot
    catch is a holder that is alive and renewing but whose session never ends (a
    measurement page left open, a wedged CLI): that reads as a source slider that does
    nothing, with no visible cause. Reads ``held_for_s``, NOT ``expires_in_s``, which
    resets on every renewal.
    """
    label = "measurement hold"
    from ...platform import control_client as control

    try:
        hold = control.get_measurement()
    except (control.ControlError, json.JSONDecodeError, UnicodeDecodeError) as e:
        return CheckResult(
            label, "skipped",
            f"jasper-control unreachable ({type(e).__name__}: {e})",
            reason=REASON_MEASUREMENT_HOLD_CONTROL_UNREACHABLE,
        )
    if not hold.get("active"):
        return CheckResult(label, "ok", "no measurement in progress")
    owner = str(hold.get("owner") or "unknown")
    held_for = hold.get("held_for_s", "")
    try:
        held_for_s = float(held_for)
    except (TypeError, ValueError):
        return CheckResult(
            label, "warn",
            f"held by {owner} but held_for_s is unreadable "
            f"({held_for!r}) — a stuck hold could not be ruled out",
            reason=REASON_MEASUREMENT_HOLD_AGE_UNREADABLE,
        )
    detail = f"held by {owner} for {held_for_s:.0f}s"
    if held_for_s > MAX_WALL_CLOCK_CEILING_S:
        return CheckResult(
            label, "warn",
            f"{detail}, past the {MAX_WALL_CLOCK_CEILING_S:.0f}s ceiling any "
            "single measurement session may run. Volume changes from a source "
            "wait or are declined until it ends. Close the measurement page "
            "(or stop the CLI) that owns it; the hold then lapses within "
            f"{MEASUREMENT_HOLD_TTL_SEC:.0f}s.",
            reason=REASON_MEASUREMENT_HOLD_STUCK,
        )
    return CheckResult(label, "ok", detail, reason=REASON_MEASUREMENT_HOLD_ACTIVE)


@doctor_check()
def check_session_volume_unresolved() -> CheckResult:
    """An unresolved measurement volume must not be silent.

    Two shapes need a recovery: a latched ``unresolved`` state, and a durably ``active``
    state with no live owner. A new measurement recovers either one first
    (``web.measurement_volume.recover``) and refuses only when that fails. Past its ceiling the
    second is drained by a status read too (``web.measurement_volume.drain_past_ceiling``),
    so it is reported as a crash remnant rather than as something to act on.
    """
    label = "session measurement volume"
    plan = SessionVolumePlan(state_path=DEFAULT_SESSION_VOLUME_STATE_PATH)
    if not plan.needs_recovery:
        return CheckResult(label, "ok", "no unresolved measurement volume")
    if plan.unresolved_volume_safety is not None:
        safety = str(
            plan.unresolved_volume_safety.get("reason")
            or "session_volume_restore_unconfirmed"
        )
        return CheckResult(
            label, "warn",
            f"a previous measurement left the volume unresolved ({safety}); "
            "the next measurement recovers it first. To recover it now, open "
            f"{speaker_url(CROSSOVER_PAGE_PATH)}",
            reason=REASON_SESSION_VOLUME_UNRESOLVED,
        )
    if plan.stale_active():
        return CheckResult(
            label, "ok",
            "a crashed session's volume state is still on disk but is past its "
            "wall-clock ceiling; the next session force-drains it",
            reason=REASON_SESSION_VOLUME_STALE_ACTIVE,
        )
    return CheckResult(
        label, "warn",
        "a measurement session's volume state is durably active with no live "
        "owner in this process; if no measurement is running, recover it at "
        f"{speaker_url(CROSSOVER_PAGE_PATH)}",
        reason=REASON_SESSION_VOLUME_ACTIVE_NO_OWNER,
    )
