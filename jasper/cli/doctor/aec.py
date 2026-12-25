# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — aec domain."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, TypeGuard
from jasper.aec.ready import aec_bridge_ready_marker_path, read_aec_bridge_ready
from jasper.aec.audio_profile_state import (
    MicProbe,
    RuntimeAecEnv,
    audio_profile_status,
    runtime_env_from_mapping,
)
from ...chip_aec.health import STATUS_READY
from jasper.platform.env_load import (
    env_file_path,
    parse_env_file as _shared_parse_env_file,
)
from jasper.platform.json_fields import finite_float
from jasper.platform.service_units import AEC_BRIDGE_SERVICE
from ...aec.bridge_config import (
    OUTPUTD_REF_UDP_HOST_ENV,
    OUTPUTD_REF_UDP_PORT_ENV, OUTPUTD_REF_UDP_PORT,
    REF_SOURCE,
)
from ...aec.bridge_telemetry import (
    BRIDGE_STATS_SCHEMA_VERSION,
    BRIDGE_STATS_STALE_SEC,
    RMS_LOG_INTERVAL_SEC,
    RMS_WINDOW_HISTORY,
    bridge_stats_freshness,
    read_bridge_stats,
)
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    REASON_MIC_ABSENT_DEFERRED,
    CheckResult,
    parked_follower_result,
    run,
)

if TYPE_CHECKING:
    from jasper.platform.status_types import OutputdStatus

REASON_AUDIO_PROFILE_OK = "audio_profile_ok"
REASON_AUDIO_PROFILE_NEEDS_ATTENTION = "audio_profile_needs_attention"

REASON_ALIGNMENT_NO_VERDICT = "alignment_no_verdict"
REASON_ALIGNMENT_READY = "alignment_ready"
REASON_ALIGNMENT_NOT_READY = "alignment_not_ready"

REASON_BRIDGE_RUNNING = "bridge_running"
REASON_BRIDGE_COMMISSIONING = "bridge_commissioning_in_progress"
REASON_BRIDGE_WRONG_FIRMWARE = "bridge_off_wrong_firmware"
REASON_BRIDGE_DOWN_READY_PRESENT = "bridge_down_ready_marker_present"
REASON_BRIDGE_DOWN_READY_ABSENT = "bridge_down_ready_marker_absent"

REASON_REF_CONTRACT_NOT_OBJECT = "ref_contract_not_object"
REASON_REF_CONTRACT_MISSING_FIELD = "ref_contract_missing_field"
REASON_REF_CONTRACT_INVALID_NUMERIC = "ref_contract_invalid_numeric"
REASON_REF_CONTRACT_INVALID_SOURCE = "ref_contract_invalid_source"
REASON_REF_CONTRACT_INVALID_ENDPOINT = "ref_contract_invalid_endpoint"
REASON_REF_CONTRACT_INVALID_FRAMES_ENQUEUED = "ref_contract_invalid_frames_enqueued"
REASON_REF_CONTRACT_SNAPSHOT_IN_FUTURE = "ref_contract_snapshot_in_future"
REASON_REF_CONTRACT_PROCESS_AGE_EXCEEDS_SNAPSHOT = (
    "ref_contract_process_age_exceeds_snapshot"
)
REASON_REF_STATS_WRITER_STALE = "ref_stats_writer_stale"
REASON_REF_CONTRACT_FRAME_AGE_NOT_NULL = "ref_contract_frame_age_not_null"
REASON_REF_CONTRACT_FRAME_AGE_EXCEEDS_PROCESS_AGE = (
    "ref_contract_frame_age_exceeds_process_age"
)
REASON_REF_ROUTE_MISMATCH = "ref_route_mismatch"
REASON_REF_STARTUP_GRACE = "ref_startup_grace"
REASON_REF_ZERO_FRAMES_AFTER_GRACE = "ref_zero_frames_after_grace"
REASON_REF_RECEIVER_STALE = "ref_receiver_stale"
REASON_REF_RECEIVER_CURRENT = "ref_receiver_current"

REASON_BRIDGE_OUTPUT_BRIDGE_NOT_RUNNING = "bridge_output_bridge_not_running"
REASON_BRIDGE_OUTPUT_REF_SILENT_NO_MUSIC = "bridge_output_ref_silent_no_music"
# Which hop `_aec_reference_failure_remediation` could name.
REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN = (
    "bridge_output_ref_silent_target_unknown"
)
REASON_BRIDGE_OUTPUT_REF_SILENT_ENDPOINT_MISMATCH = (
    "bridge_output_ref_silent_endpoint_mismatch"
)
REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED = "bridge_output_ref_silent_unconfirmed"
REASON_BRIDGE_OUTPUT_NO_WINDOWS = "bridge_output_no_windows"
# No stats snapshot of the current schema, so no window this doctor can read.
REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE = "bridge_output_windows_unreadable"
REASON_BRIDGE_OUTPUT_REF_PROVEN_HEALTHY = "bridge_output_ref_proven_healthy"
REASON_BRIDGE_OUTPUT_CHIP_ONLY = "bridge_output_chip_only"


# No XVF3800 on this box; `REASON_MIC_ABSENT_DEFERRED` when no other mic either.
REASON_DIRECT_MIC_BY_DESIGN = "direct_mic_by_design"

REASON_XVF_MIXER_CGET_FAILED = "xvf_mixer_cget_failed"
REASON_XVF_MIXER_DRIFT = "xvf_mixer_drift"


def _doctor_env_file() -> dict[str, str]:
    """The reconciler-applied runtime env, from the file and not from the calling
    shell's environment."""

    return _shared_parse_env_file(env_file_path())


def _no_chip_result(label: str) -> CheckResult | None:
    """The row of a chip check on a box with no XVF3800, or None with one. See
    ADR-0450."""
    from ...mics import xvf3800

    if xvf3800.is_present():
        return None
    if evidence.mic_presence().absent_confirmed:
        return CheckResult(
            label, "skipped",
            "no usable microphone input — see the `microphone` check, which "
            "owns the verdict",
            reason=REASON_MIC_ABSENT_DEFERRED,
        )
    return CheckResult(
        label, "skipped",
        f"no {xvf3800.DISPLAY_NAME} on this box; every other microphone runs "
        "with no echo cancel by design",
        reason=REASON_DIRECT_MIC_BY_DESIGN,
    )


def _audio_profile_status_for_doctor(
    *,
    bridge_active: bool | None = None,
    env: dict[str, str] | None = None,
    mic_probe: MicProbe | None = None,
) -> dict:
    """The read-only audio-profile status that /aec serves."""

    if bridge_active is None:
        bridge_active = evidence.unit_active(AEC_BRIDGE_SERVICE) is True
    if env is None:
        env = _doctor_env_file()
    return audio_profile_status(
        runtime_env_from_mapping(env, process_env=os.environ),
        bridge_active=bridge_active,
        mic=mic_probe,
    )

def _assess_audio_profile(status: dict) -> CheckResult:
    """Render the `/aec` audio profile as one row: ok when the chip is cancelling
    echo or the mic runs direct by design (`disabled`), and nothing is warned."""
    profile = status["audio_profile"]
    warnings = status["microphone"]["warnings"]
    state = profile["state"]
    detail = (
        f"active={profile['active'] or 'none'}, state={state}, "
        f"echo_cancelling={profile['echo_cancelling']}"
    )
    if profile["reason"]:
        detail += f"; reason={profile['reason']}"
    if profile["action"]:
        detail += f"; action={profile['action']}"
    if warnings:
        detail += "; " + " ".join(warnings)
    ok = (profile["echo_cancelling"] or state == "disabled") and not warnings
    return CheckResult(
        "Audio profile",
        "ok" if ok else "warn",
        detail,
        reason=REASON_AUDIO_PROFILE_OK if ok else REASON_AUDIO_PROFILE_NEEDS_ATTENTION,
    )

@doctor_check()
def check_audio_profile_runtime() -> CheckResult:
    """The `/aec` audio profile, as the wake page reads it."""
    parked = parked_follower_result("Audio profile")
    if parked is not None:
        return parked
    # A direct microphone has a profile of its own and is not skipped.
    no_chip = _no_chip_result("Audio profile")
    if no_chip is not None and no_chip.reason == REASON_MIC_ABSENT_DEFERRED:
        return no_chip

    return _assess_audio_profile(_audio_profile_status_for_doctor())


def _assess_chip_aec_alignment(runtime: RuntimeAecEnv) -> CheckResult:
    """Render the published chip-AEC alignment record as one doctor row.
    `jasper.chip_aec.health` judges the record. An absent one is not a fault: the
    profile stays pending until the reconciler publishes one."""

    health = runtime.chip_aec_alignment
    if not health.status:
        return CheckResult(
            "Chip-AEC alignment", "ok",
            "no alignment verdict published",
            reason=REASON_ALIGNMENT_NO_VERDICT,
        )

    detail = f"state={health.status}"
    if health.reason:
        detail += f"; {health.reason}"
    if health.status != STATUS_READY and health.action:
        detail += f"; action={health.action}"
    ready = health.status == STATUS_READY
    return CheckResult(
        "Chip-AEC alignment",
        "ok" if ready else "warn",
        detail,
        reason=REASON_ALIGNMENT_READY if ready else REASON_ALIGNMENT_NOT_READY,
    )


@doctor_check()
def check_chip_aec_alignment() -> CheckResult:
    """The reconciler's chip-AEC alignment verdict."""
    parked = parked_follower_result("Chip-AEC alignment")
    if parked is not None:
        return parked
    return _assess_chip_aec_alignment(
        runtime_env_from_mapping(_doctor_env_file(), process_env=os.environ),
    )


def _dfu_flash_remedy() -> str:
    """The DFU remedy; `xvf3800.dfu_flash_command` owns the command text."""
    from ...mics import xvf3800
    return ("docs/bringup.md 'XVF firmware: switch to 6-channel variant via DFU' has the "
            f"procedure — in-system DFU, no Safe Mode entry: {xvf3800.dfu_flash_command()}")


@doctor_check()
def check_aec_bridge_running() -> CheckResult:
    """jasper-aec-bridge carries the XVF chip's echo-cancelled primary beam (6-ch
    firmware) over UDP localhost, jasper-voice's mic source (ADR-0450). A bridge
    that is down on a box with a ready 6-ch chip is a ``fail``."""
    parked = parked_follower_result("AEC bridge")
    if parked is not None:
        return parked
    from ...mics import xvf3800
    bridge_state = evidence.unit_state(AEC_BRIDGE_SERVICE) or {}
    is_active = str(bridge_state.get("active_state") or "")
    is_enabled = str(bridge_state.get("unit_file_state") or "")

    if is_active == "active":
        # The Audio profile and Chip-AEC alignment rows judge what it carries.
        return CheckResult(
            "AEC bridge service", "ok", "running", reason=REASON_BRIDGE_RUNNING,
        )

    # The commissioner stops the whole AEC stack for its audible measurement
    # (minutes) and its marker parks every reconcile, so the bridge is down on
    # purpose.
    commission_unit = evidence.unit_state("jasper-aec-commission.service") or {}
    commission_state = str(commission_unit.get("active_state") or "")
    if commission_state in {"active", "activating", "reloading"} or Path(
        "/run/jasper-chip-aec-commission/active"
    ).exists():
        return CheckResult(
            "AEC bridge service", "ok",
            "chip-AEC commissioning in progress; bridge intentionally stopped",
            reason=REASON_BRIDGE_COMMISSIONING,
        )

    no_chip = _no_chip_result("AEC bridge service")
    if no_chip is not None:
        return no_chip

    capture_ch = xvf3800.capture_channels()
    if capture_ch != xvf3800.RECOMMENDED_CAPTURE_CHANNELS:
        return CheckResult(
            "AEC bridge service", "warn",
            f"off — XVF chip offers {capture_ch or 'no'} capture channels, not "
            f"{xvf3800.RECOMMENDED_CAPTURE_CHANNELS}. After flashing: "
            f"sudo systemctl start jasper-aec-reconcile. {_dfu_flash_remedy()}",
            reason=REASON_BRIDGE_WRONG_FIRMWARE,
        )

    # An unproven alignment does not stop the bridge (ADR-0450), so one that is down
    # here failed or was never admitted. The ready marker separates the two
    # (ADR-0224): systemd skips the unit's start while it is absent.
    ready = read_aec_bridge_ready()
    if ready.ready:
        verdict = (
            f"ready marker present (reason={ready.reason or 'unknown'}), so the "
            "reconciler admitted the bridge and the bridge itself is down. "
            "Run: journalctl -u jasper-aec-bridge -e"
        )
        down_reason = REASON_BRIDGE_DOWN_READY_PRESENT
    else:
        verdict = (
            f"ready marker {aec_bridge_ready_marker_path()} absent, so no "
            "reconcile pass has admitted the bridge and systemd skips its start "
            "condition. Run: sudo systemctl start jasper-aec-reconcile && "
            "journalctl -u jasper-aec-reconcile -e"
        )
        down_reason = REASON_BRIDGE_DOWN_READY_ABSENT
    return CheckResult(
        "AEC bridge service", "fail",
        f"is-active='{is_active}', is-enabled='{is_enabled}'. "
        "AEC should be on (6-ch firmware loaded) but the bridge "
        f"isn't running: {verdict}",
        reason=down_reason,
    )


def _finite_number(value: object, field: str) -> float:
    """A finite float from untrusted snapshot JSON, else ValueError."""
    number = finite_float(value)
    if number is None:
        raise ValueError(f"{field} is not a number")
    return number


def _nonnegative_number(value: object, field: str) -> float:
    number = _finite_number(value, field)
    if number < 0:
        raise ValueError(f"{field} must be finite and nonnegative")
    return number


class _RmsWindow(NamedTuple):
    """One finished RMS window as the bridge publishes it
    (`jasper/aec/bridge_telemetry.py`, `rms.windows`). `mic` is the chip's raw
    mic-0 channel, or the capture lane when no raw frame arrived."""

    ref: float
    mic: float


def _current_schema(stats: dict | None) -> TypeGuard[dict]:
    """The bridge and this doctor deploy together, so only the current schema is
    readable."""
    return (
        isinstance(stats, dict)
        and stats.get("schema_version") == BRIDGE_STATS_SCHEMA_VERSION
    )


def _rms_window_entries(stats: dict) -> list | None:
    """The raw `rms.windows` list, or None when there is no usable block."""
    rms = stats.get("rms")
    entries = rms.get("windows") if isinstance(rms, dict) else None
    return entries if isinstance(entries, list) else None


def _rms_windows_from_stats(
    stats: dict, now_monotonic: float,
) -> list[_RmsWindow] | None:
    """The RMS windows the running bridge published, or None when there is no usable
    `rms.windows` block.

    The stats writer is its own thread, so a wedged processing loop keeps
    republishing the last windows it produced; windows older than
    `_AEC_RMS_WINDOW_SPAN_SEC` are dropped as stale.
    """
    entries = _rms_window_entries(stats)
    if entries is None:
        return None
    cutoff_ms = (now_monotonic - _AEC_RMS_WINDOW_SPAN_SEC) * 1000.0
    windows: list[_RmsWindow] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            at_ms = _nonnegative_number(
                entry.get("monotonic_ms"), "monotonic_ms",
            )
            window = _RmsWindow(
                ref=_nonnegative_number(entry.get("ref"), "ref"),
                mic=_nonnegative_number(entry.get("mic"), "mic"),
            )
        except ValueError:
            continue
        if at_ms >= cutoff_ms:
            windows.append(window)
    return windows


# RMS. Ambient room (no music) puts mic at ~600 at our chip-side AGC config; music
# playback puts it at 1500-3000+.
_AEC_MIC_MUSIC_THRESHOLD = 1500

# RMS. A healthy reference during music is 1000+.
_AEC_REF_SILENT_THRESHOLD = 50

# The whole history the bridge republishes: long enough to ride past the transient of
# an install's bridge restart.
_AEC_RMS_WINDOW_SPAN_SEC = RMS_WINDOW_HISTORY * RMS_LOG_INTERVAL_SEC

# A bridge younger than this has not necessarily bound its receiver yet.
_AEC_REFERENCE_INPUT_STARTUP_GRACE_SEC = 10.0
# outputd publishes a 20 ms reference frame continuously, so a gap this long
# past the grace is a stopped receiver, not a lull.
_AEC_REFERENCE_INPUT_STALE_SEC = 5.0


def _outputd_reference_localization(
    status: OutputdStatus | None,
    *,
    expected_endpoint: str,
    error: str | None = None,
) -> str:
    """Sender-side state. It is not proof that the receiver got anything."""

    if error:
        return f"outputd STATUS unavailable ({error})"
    if not isinstance(status, dict):
        return "outputd STATUS unavailable"
    reference_outputs = status.get("reference_outputs")
    if not isinstance(reference_outputs, dict):
        return "outputd STATUS missing reference_outputs"

    target = reference_outputs.get("udp_target")
    active = reference_outputs.get("udp_active")
    error_count = reference_outputs.get("udp_error_count")
    if target != expected_endpoint:
        return (
            f"outputd STATUS udp_target={target!r}, expected "
            f"{expected_endpoint!r}"
        )
    if active is not True:
        return (
            "outputd STATUS reports UDP inactive "
            f"(cumulative udp_error_count={error_count!r})"
        )
    if isinstance(error_count, int) and not isinstance(error_count, bool):
        error_detail = f", cumulative udp_error_count={error_count}"
    else:
        error_detail = ", udp_error_count unavailable"
    return (
        "outputd STATUS claims UDP sender active"
        f"{error_detail}; send success is not receiver proof"
    )


def _assess_aec_reference_input_from_stats(
    stats: dict[str, object],
    now_monotonic: float,
    *,
    expected_endpoint: str,
    outputd_status: OutputdStatus | None = None,
    outputd_status_error: str | None = None,
) -> tuple[CheckResult, bool]:
    """Assess the bridge-side reference receiver's progress.

    ``(result, startup_grace)``: the caller skips the window content assessment
    during the startup grace. A malformed or stale snapshot fails closed.
    """
    localization = _outputd_reference_localization(
        outputd_status,
        expected_endpoint=expected_endpoint,
        error=outputd_status_error,
    )

    def fail_contract(detail: str, reason: str) -> tuple[CheckResult, bool]:
        return (
            CheckResult(
                "AEC bridge output", "fail",
                f"bridge stats schema v{BRIDGE_STATS_SCHEMA_VERSION} is "
                f"untrustworthy: "
                f"{detail}. {localization}",
                reason=reason,
            ),
            False,
        )

    if _rms_window_entries(stats) is None:
        return fail_contract(
            "rms.windows is missing or not a list",
            REASON_REF_CONTRACT_MISSING_FIELD,
        )

    reference_input = stats.get("reference_input")
    if not isinstance(reference_input, dict):
        return fail_contract(
            "reference_input is missing or not an object",
            REASON_REF_CONTRACT_NOT_OBJECT,
        )
    try:
        source = reference_input["source"]
        endpoint = reference_input["endpoint"]
        frames_enqueued = reference_input["frames_enqueued"]
        last_frame_age_ms = reference_input["last_frame_age_ms"]
        snapshot_monotonic_ms = _nonnegative_number(
            reference_input["snapshot_monotonic_ms"],
            "reference_input.snapshot_monotonic_ms",
        )
        process_age_ms = _nonnegative_number(
            reference_input["process_age_ms"],
            "reference_input.process_age_ms",
        )
        current_monotonic_sec = _nonnegative_number(
            now_monotonic,
            "doctor monotonic clock",
        )
    except KeyError as exc:
        return fail_contract(
            f"missing required field {exc.args[0]!r}",
            REASON_REF_CONTRACT_MISSING_FIELD,
        )
    except (TypeError, ValueError, OverflowError) as exc:
        return fail_contract(str(exc), REASON_REF_CONTRACT_INVALID_NUMERIC)

    if not isinstance(source, str) or not source:
        return fail_contract(
            "reference_input.source is not a nonempty string",
            REASON_REF_CONTRACT_INVALID_SOURCE,
        )
    if not isinstance(endpoint, str) or not endpoint:
        return fail_contract(
            "reference_input.endpoint is not a nonempty string",
            REASON_REF_CONTRACT_INVALID_ENDPOINT,
        )
    if (
        isinstance(frames_enqueued, bool)
        or not isinstance(frames_enqueued, int)
        or frames_enqueued < 0
        or frames_enqueued > (1 << 64) - 1
    ):
        return fail_contract(
            "reference_input.frames_enqueued is not a nonnegative uint64",
            REASON_REF_CONTRACT_INVALID_FRAMES_ENQUEUED,
        )

    snapshot_monotonic_sec = snapshot_monotonic_ms / 1000.0
    process_age_at_snapshot_sec = process_age_ms / 1000.0
    snapshot_age_sec = current_monotonic_sec - snapshot_monotonic_sec
    if snapshot_age_sec < 0:
        return fail_contract(
            "reference_input.snapshot_monotonic_ms is in the future",
            REASON_REF_CONTRACT_SNAPSHOT_IN_FUTURE,
        )
    if process_age_at_snapshot_sec > snapshot_monotonic_sec:
        return fail_contract(
            "reference_input.process_age_ms exceeds the same-boot monotonic snapshot",
            REASON_REF_CONTRACT_PROCESS_AGE_EXCEEDS_SNAPSHOT,
        )
    freshness = bridge_stats_freshness(stats, current_monotonic_sec)
    if freshness.state == "stale":
        return fail_contract(
            f"stats writer has not advanced for {snapshot_age_sec:.2f}s "
            f"(limit {BRIDGE_STATS_STALE_SEC:g}s)",
            REASON_REF_STATS_WRITER_STALE,
        )

    process_age_sec = process_age_at_snapshot_sec + snapshot_age_sec
    if frames_enqueued == 0:
        if last_frame_age_ms is not None:
            return fail_contract(
                "last_frame_age_ms must be null when frames_enqueued is zero",
                REASON_REF_CONTRACT_FRAME_AGE_NOT_NULL,
            )
        receiver_age_sec: float | None = None
    else:
        try:
            receiver_age_at_snapshot_sec = _nonnegative_number(
                last_frame_age_ms,
                "reference_input.last_frame_age_ms",
            ) / 1000.0
        except (TypeError, ValueError, OverflowError) as exc:
            return fail_contract(str(exc), REASON_REF_CONTRACT_INVALID_NUMERIC)
        if receiver_age_at_snapshot_sec > process_age_at_snapshot_sec:
            return fail_contract(
                "last_frame_age_ms exceeds process_age_ms",
                REASON_REF_CONTRACT_FRAME_AGE_EXCEEDS_PROCESS_AGE,
            )
        receiver_age_sec = receiver_age_at_snapshot_sec + snapshot_age_sec

    if source != REF_SOURCE or endpoint != expected_endpoint:
        return (
            CheckResult(
                "AEC bridge output", "fail",
                "bridge reference receiver does not match configured "
                f"outputd UDP input: source={source!r}, endpoint={endpoint!r}, "
                f"expected source='outputd_udp', endpoint={expected_endpoint!r}; "
                f"{localization}",
                reason=REASON_REF_ROUTE_MISMATCH,
            ),
            False,
        )

    if process_age_sec <= _AEC_REFERENCE_INPUT_STARTUP_GRACE_SEC:
        age_detail = (
            "no reference frame received yet"
            if receiver_age_sec is None
            else f"last reference frame age={receiver_age_sec:.2f}s"
        )
        return (
            CheckResult(
                "AEC bridge output", "ok",
                f"reference receiver is within its "
                f"{_AEC_REFERENCE_INPUT_STARTUP_GRACE_SEC:g}s startup grace "
                f"({age_detail}; process age={process_age_sec:.2f}s)",
                reason=REASON_REF_STARTUP_GRACE,
            ),
            True,
        )

    if receiver_age_sec is None:
        return (
            CheckResult(
                "AEC bridge output", "fail",
                "bridge has received zero complete 20 ms reference frames "
                f"after {process_age_sec:.1f}s; outputd UDP reference receiver "
                f"is not making progress. {localization}",
                reason=REASON_REF_ZERO_FRAMES_AFTER_GRACE,
            ),
            False,
        )
    if receiver_age_sec > _AEC_REFERENCE_INPUT_STALE_SEC:
        return (
            CheckResult(
                "AEC bridge output", "fail",
                f"bridge outputd UDP reference receiver is stale: last complete "
                f"20 ms frame age={receiver_age_sec:.2f}s exceeds "
                f"{_AEC_REFERENCE_INPUT_STALE_SEC:g}s; frames_enqueued="
                f"{frames_enqueued}. A carried-forward AEC frame and historical "
                f"RMS cannot prove current receiver progress. {localization}",
                reason=REASON_REF_RECEIVER_STALE,
            ),
            False,
        )
    return (
        CheckResult(
            "AEC bridge output", "ok",
            f"outputd UDP reference receiver current: last complete 20 ms frame "
            f"age={receiver_age_sec:.2f}s, frames_enqueued={frames_enqueued}",
            reason=REASON_REF_RECEIVER_CURRENT,
        ),
        False,
    )

def _assess_aec_bridge_output(
    windows: list[_RmsWindow],
    music_chain_active: bool | None = None,
    *,
    trusted_reference_identity: tuple[str, str | None],
    outputd_status: OutputdStatus | None = None,
) -> CheckResult:
    """Assess the RMS windows the bridge published. Pure function.

    ONE recent window with reference signal proves that the reference chain works.
    Silent-reference windows beside it are acoustic sources the speaker never played
    (room voice, ambient noise pumped by the ASR-beam AGC). Assistant TTS is not one
    of them: it takes the same fan-in → CamillaDSP → outputd path as music.

    `music_chain_active=False` turns the FAIL into an OK: with no renderer writing
    the loopback, a silent reference proves nothing. It means "no snd-aloop renderer
    lane is open", NOT "the speaker is silent": USB Audio Input reaches the DAC
    without one (ADR-0107). None is unknown, so the FAIL stands.
    """
    silent_ref_count = 0
    healthy_ref_windows = 0
    total_windows = len(windows)

    for w in windows:
        if w.ref >= _AEC_REF_SILENT_THRESHOLD:
            healthy_ref_windows += 1
        # `mic` is the raw mic-0 channel, measured at ~1.2-1.8x the cancelled
        # beams.
        if w.mic > _AEC_MIC_MUSIC_THRESHOLD and w.ref < _AEC_REF_SILENT_THRESHOLD:
            silent_ref_count += 1

    if silent_ref_count >= 5 and healthy_ref_windows == 0:
        # No renderer writes the loopback, so a silent ref is expected.
        if music_chain_active is False:
            return CheckResult(
                "AEC bridge output", "ok",
                f"{silent_ref_count} mic-loud windows have "
                f"ref<{_AEC_REF_SILENT_THRESHOLD} but loopback playback is "
                f"closed (no snd-aloop renderer lane open) — mic-loud "
                f"bursts are most likely room voice or ambient noise. This "
                f"gate sees only the snd-aloop renderer lanes. If the "
                f"speaker WAS playing — USB Audio Input is invisible here "
                f"— the silent ref is unexplained; check outputd's "
                f"reference publisher. The reference itself is outputd's "
                f"speaker monitor, so program audio on ANY transport "
                f"exercises the ref path; only this gate is snd-aloop-scoped.",
                reason=REASON_BRIDGE_OUTPUT_REF_SILENT_NO_MUSIC,
            )
        remediation_text, remediation_reason = _aec_reference_failure_remediation(
            outputd_status=outputd_status,
            trusted_reference_identity=trusted_reference_identity,
        )
        return CheckResult(
            "AEC bridge output", "fail",
            f"{silent_ref_count} recent windows show mic>{_AEC_MIC_MUSIC_THRESHOLD} "
            f"RMS with ref<{_AEC_REF_SILENT_THRESHOLD} RMS and zero windows show "
            f"ref signal — the bridge receives speaker-monitor frames, but "
            f"they are silent while the mic captures audio. " + remediation_text,
            reason=remediation_reason,
        )

    # An active bridge publishes a window every RMS_LOG_INTERVAL_SEC, so an empty
    # span is missing evidence: a restart loop or a wedged processing thread.
    if total_windows == 0:
        return CheckResult(
            "AEC bridge output", "warn",
            "the bridge has published no RMS window in the last "
            f"{_AEC_RMS_WINDOW_SPAN_SEC:g}s while running (expected periodic "
            "windows) — it may have just restarted, or its processing loop "
            "is wedged. Check: journalctl -u jasper-aec-bridge -e",
            reason=REASON_BRIDGE_OUTPUT_NO_WINDOWS,
        )

    # Loud room voice raises mic above the music threshold while the reference
    # correctly carries no program audio.
    if silent_ref_count >= 5 and healthy_ref_windows > 0:
        return CheckResult(
            "AEC bridge output", "ok",
            f"{silent_ref_count} mic-loud windows have ref<{_AEC_REF_SILENT_THRESHOLD} "
            f"(likely room voice or ambient noise — sound the speaker never "
            f"played is absent from the reference by design); ref path proven "
            f"healthy in {healthy_ref_windows}/{total_windows} windows",
            reason=REASON_BRIDGE_OUTPUT_REF_PROVEN_HEALTHY,
        )

    # The bridge runs no canceller, so there is no attenuation to evaluate.
    return CheckResult(
        "AEC bridge output", "ok",
        f"chip AEC: {total_windows} recent windows; ref carried signal "
        f"in {healthy_ref_windows}/{total_windows} (the chip cancels "
        f"upstream, so this profile logs no attenuation to evaluate)",
        reason=REASON_BRIDGE_OUTPUT_CHIP_ONLY,
    )

def _loopback_playback_active() -> bool:
    """True if any renderer is currently writing the music-chain loopback.

    Reads `/proc/asound/Loopback/pcm0p/sub*/status`: an open subdevice prints
    `state: …\\nowner_pid: …`, a closed one the single word `closed`. Input lanes
    are 0..4.

    Blind spot: USB Audio Input is captured by jasper-fanin straight from
    hw:UAC2Gadget, so False does not mean "nothing is playing".
    """
    def first_line(text: str) -> str:
        return text.splitlines()[0].strip() if text else ""

    return any(
        index <= 4 and first_line(status) not in ("", "closed")
        for index, status in evidence.loopback_substreams().items()
    )

@doctor_check(exclusive_group="audio-probe")
def check_aec_bridge_output_health() -> CheckResult:
    """A running bridge can still deliver a silent AEC reference. This judges its
    stats snapshot.

    The outputd-UDP receiver's progress comes first: a freshness failure returns
    before the RMS windows or the USB-blind loopback heuristic can hide it. A
    freshness success proves only transport/queue admission, so the windows are
    still assessed. No snapshot of the current schema is missing evidence: warn."""
    parked = parked_follower_result("AEC bridge output")
    if parked is not None:
        return parked
    is_active = str(
        (evidence.unit_state(AEC_BRIDGE_SERVICE) or {}).get("active_state")
        or ""
    )
    if is_active != "active":
        return CheckResult(
            "AEC bridge output", "skipped",
            "(bridge not running — see AEC bridge service check above)",
            reason=REASON_BRIDGE_OUTPUT_BRIDGE_NOT_RUNNING,
        )

    expected_endpoint = (
        f"{os.environ.get(OUTPUTD_REF_UDP_HOST_ENV, '127.0.0.1').strip()}:"
        f"{os.environ.get(OUTPUTD_REF_UDP_PORT_ENV, str(OUTPUTD_REF_UDP_PORT)).strip()}"
    )
    bridge_stats = _read_bridge_stats_snapshot()
    if not _current_schema(bridge_stats):
        return CheckResult(
            "AEC bridge output", "warn",
            "the running bridge's output content is unobserved: it published "
            f"no readable stats snapshot of schema v{BRIDGE_STATS_SCHEMA_VERSION}",
            reason=REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE,
        )
    now_monotonic = time.monotonic()
    stats_result, startup_grace = _assess_aec_reference_input_from_stats(
        bridge_stats,
        now_monotonic,
        expected_endpoint=expected_endpoint,
    )
    if stats_result.status == "fail":
        return _assess_aec_reference_input_from_stats(
            bridge_stats,
            now_monotonic,
            expected_endpoint=expected_endpoint,
            outputd_status=_read_outputd_status_for_aec_reference(),
        )[0]
    if startup_grace:
        return stats_result
    # The reference assessor proved that source and endpoint match this outputd
    # route.
    trusted_reference_identity = ("outputd_udp", expected_endpoint)

    # A missing `rms.windows` block already failed above.
    windows = _rms_windows_from_stats(bridge_stats, now_monotonic) or []
    music_chain_active = _loopback_playback_active()
    content_result = _assess_aec_bridge_output(
        windows,
        music_chain_active=music_chain_active,
        trusted_reference_identity=trusted_reference_identity,
    )
    if content_result.status == "fail":
        content_result = _assess_aec_bridge_output(
            windows,
            music_chain_active=music_chain_active,
            trusted_reference_identity=trusted_reference_identity,
            outputd_status=_read_outputd_status_for_aec_reference(),
        )
    content_result.detail += f"; {stats_result.detail}"
    return content_result


def _read_bridge_stats_snapshot() -> dict | None:
    return read_bridge_stats()


def _valid_udp_endpoint(value: object) -> bool:
    if not isinstance(value, str):
        return False
    host, separator, raw_port = value.rpartition(":")
    try:
        port = int(raw_port)
    except ValueError:
        return False
    return bool(separator and host and 0 < port <= 65535)


def _read_outputd_status_for_aec_reference() -> OutputdStatus | None:
    """The per-run cached outputd STATUS read, fail-soft."""
    return evidence.outputd_status().payload


def _aec_reference_failure_remediation(
    *,
    outputd_status: OutputdStatus | None,
    trusted_reference_identity: tuple[str, str | None],
) -> tuple[str, str]:
    """(advice text, reason) for the silent-reference FAIL row; the reason names the
    hop the localization could prove broken."""
    source, bridge_endpoint = trusted_reference_identity
    references = (
        outputd_status.get("reference_outputs")
        if isinstance(outputd_status, dict)
        else None
    )
    if not isinstance(references, dict):
        return (
            f"Bridge runtime provenance reports source={source} at "
            f"{bridge_endpoint}, but outputd STATUS/reference_outputs is "
            "unavailable, so the publisher endpoint and health cannot be "
            "compared. Run `sudo systemctl start jasper-aec-reconcile`, "
            "restart jasper-outputd and jasper-aec-bridge, and inspect both "
            "service journals if the reference remains silent.",
            REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN,
        )

    outputd_target = references.get("udp_target")
    udp_active = references.get("udp_active")
    udp_error_count = references.get("udp_error_count")
    target_text = outputd_target if isinstance(outputd_target, str) else "unknown"
    active_text = str(udp_active) if isinstance(udp_active, bool) else "unknown"
    error_text = (
        str(udp_error_count)
        if isinstance(udp_error_count, int)
        and not isinstance(udp_error_count, bool)
        and udp_error_count >= 0
        else "unknown"
    )
    observed = (
        f"Bridge runtime provenance reports source={source} at "
        f"{bridge_endpoint}; outputd STATUS reports "
        f"reference_outputs.udp_target={target_text!r}, "
        f"udp_active={active_text}, udp_error_count={error_text}. "
    )
    if not _valid_udp_endpoint(outputd_target):
        return observed + (
            "outputd STATUS has no comparable UDP target, so doctor cannot "
            "declare an endpoint match or mismatch. Run `sudo systemctl start "
            "jasper-aec-reconcile`, restart jasper-outputd and "
            "jasper-aec-bridge, and inspect outputd's STATUS/journal if the "
            "target remains unavailable."
        ), REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN
    if outputd_target != bridge_endpoint:
        return observed + (
            "The publisher target and bridge receiver do not match. Run "
            "`sudo systemctl start jasper-aec-reconcile`, then restart "
            "jasper-outputd and jasper-aec-bridge so both ends load the same "
            "endpoint."
        ), REASON_BRIDGE_OUTPUT_REF_SILENT_ENDPOINT_MISMATCH
    if udp_active is not True:
        return observed + (
            "The configured endpoint matches, but outputd does not report its "
            "UDP publisher active. Reconcile the reference route and restart "
            "jasper-outputd; restart jasper-aec-bridge too if the receiver "
            "still sees silence."
        ), REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED
    return observed + (
        "The endpoint matches and outputd reports the publisher active; a UDP "
        "send does not prove the receiver consumed it. Restart "
        "jasper-aec-bridge to rebind the receiver, then reconcile/restart "
        "jasper-outputd if silence persists. udp_error_count is cumulative; "
        "inspect the outputd journal if it is increasing."
    ), REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED


@doctor_check(exclusive_group="audio-probe", probe=True)
def check_xvf_mixer_state() -> CheckResult:
    """The XVF chip exposes each capture channel as a kernel ALSA mixer slot. When it
    is flashed from 2-ch to 6-ch firmware, ALSA gives ch2-5 new slots at off / 0 dB
    and `alsactl restore` persists that across reboot, which silently kills the raw
    mics. The reconciler's `repair_mixer` heals it."""
    from ...mics import xvf3800
    no_chip = _no_chip_result("XVF mixer state")
    if no_chip is not None:
        return no_chip
    card = xvf3800.alsa_card_name()
    # cget: these controls are in no aggregated "simple control" group, so
    # `amixer get` misses them.
    sw = run(["amixer", "-c", card, "cget",
               f"name={xvf3800.MIXER_CAPTURE_SWITCH}"])
    vol = run(["amixer", "-c", card, "cget",
                f"name={xvf3800.MIXER_CAPTURE_VOLUME}"])
    if sw.returncode != 0 or vol.returncode != 0:
        return CheckResult("XVF mixer state", "warn", "amixer cget failed",
                           reason=REASON_XVF_MIXER_CGET_FAILED)

    def _extract_values(out: str) -> str | None:
        for line in out.split("\n"):
            if ": values=" in line:
                return line.split("values=", 1)[1].strip()
        return None

    switch = _extract_values(sw.stdout) or ""
    volume = _extract_values(vol.stdout) or ""
    switch_norm = switch.replace(" ", "")
    nch = xvf3800.RECOMMENDED_CAPTURE_CHANNELS
    expected_sw = ",".join(["on"] * nch)
    try:
        volume_vals = [int(v.strip()) for v in volume.split(",") if v.strip()]
    except ValueError:
        volume_vals = []
    volume_ok = len(volume_vals) >= nch and all(v >= 50 for v in volume_vals[:nch])

    if switch_norm == expected_sw and volume_ok:
        return CheckResult(
            "XVF mixer state", "ok",
            f"all {nch} capture channels open (switch={switch_norm}, vol={volume})",
        )

    issues = []
    if switch_norm != expected_sw:
        issues.append(f"Capture Switch is {switch_norm or '<empty>'} (expected {expected_sw})")
    if not volume_ok:
        issues.append(f"Capture Volume is {volume or '<empty>'} (expected ≥50 on all {nch})")
    return CheckResult(
        "XVF mixer state", "fail",
        " | ".join(issues)
        + ". Heal: sudo /usr/local/sbin/jasper-aec-reconcile --reason heal "
        "(reconciler will reset switch/volume + alsactl store)",
        reason=REASON_XVF_MIXER_DRIFT,
    )
