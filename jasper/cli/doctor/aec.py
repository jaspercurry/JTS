# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — aec domain."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import NamedTuple, TypeGuard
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

REASON_REF_STATS_UNREADABLE = "ref_stats_unreadable"
REASON_REF_STATS_WRITER_STALE = "ref_stats_writer_stale"
REASON_REF_ROUTE_MISMATCH = "ref_route_mismatch"
REASON_REF_STARTUP_GRACE = "ref_startup_grace"
REASON_REF_ZERO_FRAMES_AFTER_GRACE = "ref_zero_frames_after_grace"
REASON_REF_RECEIVER_STALE = "ref_receiver_stale"
REASON_REF_RECEIVER_CURRENT = "ref_receiver_current"

REASON_BRIDGE_OUTPUT_BRIDGE_NOT_RUNNING = "bridge_output_bridge_not_running"
REASON_BRIDGE_OUTPUT_REF_SILENT_NO_MUSIC = "bridge_output_ref_silent_no_music"
# Which hop `_publisher` could name.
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


def _rms_windows_from_stats(stats: dict, now_monotonic: float) -> list[_RmsWindow]:
    """The RMS windows the running bridge published.

    The stats writer is its own thread, so a wedged processing loop keeps
    republishing the last windows it produced; windows older than
    `_AEC_RMS_WINDOW_SPAN_SEC` are dropped as stale.
    """
    cutoff_ms = (now_monotonic - _AEC_RMS_WINDOW_SPAN_SEC) * 1000.0
    return [
        _RmsWindow(ref=float(w["ref"]), mic=float(w["mic"]))
        for w in stats["rms"]["windows"]
        if w["monotonic_ms"] >= cutoff_ms
    ]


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


def _publisher(endpoint: str) -> tuple[str, str, str]:
    """(reason, what outputd STATUS says of its UDP sender, the remedy). Read only
    for a failing row; a successful send is not receiver proof."""
    restart = (
        "Run `sudo systemctl start jasper-aec-reconcile`, then restart "
        "jasper-outputd and jasper-aec-bridge."
    )
    status = evidence.outputd_status().payload
    if status is None:
        return (
            REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN,
            "outputd STATUS unavailable", restart,
        )
    out = status["reference_outputs"]
    target, active = out["udp_target"], out["udp_active"]
    seen = (
        f"outputd sends to {target}, udp_active={active}, "
        f"udp_error_count={out['udp_error_count']}"
    )
    if not target:
        return REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN, seen, restart
    if target != endpoint:
        return REASON_BRIDGE_OUTPUT_REF_SILENT_ENDPOINT_MISMATCH, seen, restart
    return REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED, seen, (
        "Restart jasper-aec-bridge, then jasper-outputd if the reference stays silent."
        if active else restart
    )


def _assess_reference_receiver(
    stats: dict, now_monotonic: float, *, endpoint: str,
) -> tuple[CheckResult, bool]:
    """``(row, startup_grace)``: whether the bridge's reference receiver makes
    progress. The caller skips the window assessment during the grace."""
    label = "AEC bridge output"

    def failed(reason: str, detail: str) -> tuple[CheckResult, bool]:
        _reason, seen, remedy = _publisher(endpoint)
        return CheckResult(label, "fail", f"{detail}; {seen}", reason=reason, remedy=remedy), False

    fresh = bridge_stats_freshness(stats, now_monotonic)
    if fresh.state == "stale":
        return failed(
            REASON_REF_STATS_WRITER_STALE,
            f"the bridge's stats writer has not advanced for {fresh.age_sec:.2f}s "
            f"(limit {BRIDGE_STATS_STALE_SEC:g}s)",
        )
    if fresh.state != "fresh" or fresh.age_sec is None:
        return failed(REASON_REF_STATS_UNREADABLE, "the bridge's stats snapshot is unreadable")
    ref = stats["reference_input"]
    if (ref["source"], ref["endpoint"]) != (REF_SOURCE, endpoint):
        return failed(
            REASON_REF_ROUTE_MISMATCH,
            f"the bridge listens on {ref['source']} {ref['endpoint']}, not on "
            f"{REF_SOURCE} {endpoint}",
        )
    process_age = ref["process_age_ms"] / 1000.0 + fresh.age_sec
    frame_age = (
        None if ref["last_frame_age_ms"] is None
        else ref["last_frame_age_ms"] / 1000.0 + fresh.age_sec
    )
    seen = "no reference frame yet" if frame_age is None else (
        f"last reference frame {frame_age:.2f}s ago"
    )
    if process_age <= _AEC_REFERENCE_INPUT_STARTUP_GRACE_SEC:
        return CheckResult(
            label, "ok", f"the bridge started {process_age:.1f}s ago; {seen}",
            reason=REASON_REF_STARTUP_GRACE,
        ), True
    if frame_age is None:
        return failed(REASON_REF_ZERO_FRAMES_AFTER_GRACE, f"{seen} after {process_age:.1f}s")
    if frame_age > _AEC_REFERENCE_INPUT_STALE_SEC:
        return failed(REASON_REF_RECEIVER_STALE, seen)
    return CheckResult(
        label, "ok", f"{seen}, frames_enqueued={ref['frames_enqueued']}",
        reason=REASON_REF_RECEIVER_CURRENT,
    ), False


def _assess_aec_bridge_output(
    windows: list[_RmsWindow],
    music_chain_active: bool | None = None,
    *,
    endpoint: str,
) -> CheckResult:
    """Assess the RMS windows the bridge published.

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
        reason, seen, remedy = _publisher(endpoint)
        return CheckResult(
            "AEC bridge output", "fail",
            f"{silent_ref_count} recent windows show mic>{_AEC_MIC_MUSIC_THRESHOLD} "
            f"RMS with ref<{_AEC_REF_SILENT_THRESHOLD} RMS and no window shows a ref "
            f"signal: the reference arrives silent; {seen}",
            reason=reason, remedy=remedy,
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
    bridge_stats = read_bridge_stats()
    if not _current_schema(bridge_stats):
        return CheckResult(
            "AEC bridge output", "warn",
            "the running bridge's output content is unobserved: it published "
            f"no readable stats snapshot of schema v{BRIDGE_STATS_SCHEMA_VERSION}",
            reason=REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE,
        )
    now_monotonic = time.monotonic()
    receiver, startup_grace = _assess_reference_receiver(
        bridge_stats, now_monotonic, endpoint=expected_endpoint,
    )
    if receiver.status == "fail" or startup_grace:
        return receiver
    result = _assess_aec_bridge_output(
        _rms_windows_from_stats(bridge_stats, now_monotonic),
        music_chain_active=_loopback_playback_active(),
        endpoint=expected_endpoint,
    )
    result.detail += f"; {receiver.detail}"
    return result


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
