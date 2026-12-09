# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read-only audio profile classification.

This module is intentionally small. It does not open audio devices, call
systemd, write env files, or touch the XVF chip: the one probe it owns
(`probe_xvf_mic`) reads /proc/asound identity only. Callers hand it the
observed facts, and it turns them into the shared vocabulary that status
surfaces can show consistently.

Why this exists: `/aec`, `/assistant/wake/` and `jasper-doctor` all need
the same runtime truth. That classification should not live in one HTTP
handler.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from jasper.chip_aec.health import (
    ACTION_RECOMMISSION, ACTION_WAIT_FOR_OUTPUTD, ENV_KEYS, STATUS_DISCLOSED_STALE,
    STATUS_READY,
    AlignmentHealth,
)
from jasper.platform.env_load import parse_bool_value
from jasper.mics import xvf3800
from jasper.mics.xvf3800 import (
    AEC_MIC_DEVICE_ENV,
    CHIP_AEC_ENABLED_ENV,
    CHIP_AEC_PRIMARY_LEG_ENV,
)


# The `/aec` `audio_profile.active` values: the engine on the wake path.
PROFILE_XVF_CHIP_AEC = "xvf_chip_aec"
PROFILE_DIRECT_MIC = "direct_mic"

AEC_MODE_AUTO = "auto"


@dataclass(frozen=True)
class AecIntent:
    """The wake-leg intent the doctor's `Wake legs` row reads
    (jasper/cli/doctor/wake.py). One audio input path is left (ADR-0458), so
    it follows from the mic alone."""

    mode: str = AEC_MODE_AUTO
    chip_aec_enabled: bool = False
    chip_aec_150_enabled: bool = False
    chip_aec_210_enabled: bool = False


@dataclass(frozen=True)
class RuntimeAecEnv:
    """Reconciler-applied runtime env read from `/etc/jasper/jasper.env`."""

    primary_device: str = "Array"
    aec_device: str = "Array"
    mic_variant: str = ""
    mic_geometry: str = ""
    mic_display_name: str = ""
    chip_beam_plan: str = ""
    chip_primary_leg: str = "chip_aec_150"
    chip_enabled: bool = False
    chip_aec_alignment: AlignmentHealth = AlignmentHealth("")


@dataclass(frozen=True)
class MicProbe:
    """Cheap, non-streaming mic probe result."""

    xvf_present: bool
    capture_channels: int | None
    recommended_channels: int = 6
    display_name: str = "Seeed ReSpeaker XVF3800 (USB UA)"
    alsa_card_name: str = ""
    variant_id: str = ""
    geometry: str = ""
    chip_beam_plan: str = ""
    chip_aec_supported: bool = False
    probe_error: str | None = None


def normalize_aec_mode(raw: str) -> str:
    value = raw.strip().strip("'\"").lower()
    return AEC_MODE_AUTO if value in ("", AEC_MODE_AUTO) else "disabled"


def resolve_audio_input_intent(
    intent: AecIntent,
    *,
    chip_available: bool,
) -> AecIntent:
    """Chip AEC on the primary beam where the mic has it, else the direct mic."""

    del intent
    return AecIntent(
        mode=AEC_MODE_AUTO if chip_available else "disabled",
        chip_aec_enabled=chip_available,
    )


def chip_aec_requested(mic: MicProbe) -> bool:
    """A present XVF always asks for chip AEC, whatever it ends up running."""

    return mic.xvf_present or mic.chip_aec_supported


def env_value(
    env: Mapping[str, str],
    key: str,
    default: str = "",
    *,
    process_env: Mapping[str, str] | None = None,
) -> str:
    """Read a key from a fresh env-file mapping with optional fallback.

    Long-lived daemons like jasper-control should pass a freshly parsed
    `/etc/jasper/jasper.env` mapping first because `os.environ` can be
    stale after the reconciler mutates the env file.
    """

    if key in env:
        return env[key]
    if process_env is not None:
        return process_env.get(key, default)
    return default


def runtime_env_from_mapping(
    env: Mapping[str, str],
    *,
    process_env: Mapping[str, str] | None = None,
) -> RuntimeAecEnv:
    """Build the runtime AEC env snapshot from env-file key/value data."""

    return RuntimeAecEnv(
        primary_device=env_value(env, "JASPER_MIC_DEVICE", "Array", process_env=process_env),
        aec_device=env_value(env, AEC_MIC_DEVICE_ENV, "Array", process_env=process_env),
        mic_variant=env_value(env, "JASPER_XVF_VARIANT", "", process_env=process_env),
        mic_geometry=env_value(env, "JASPER_XVF_GEOMETRY", "", process_env=process_env),
        mic_display_name=env_value(
            env,
            "JASPER_XVF_DISPLAY_NAME",
            "",
            process_env=process_env,
        ),
        chip_beam_plan=env_value(
            env,
            "JASPER_XVF_CHIP_BEAM_PLAN",
            "",
            process_env=process_env,
        ),
        chip_primary_leg=env_value(
            env,
            CHIP_AEC_PRIMARY_LEG_ENV,
            "chip_aec_150",
            process_env=process_env,
        ),
        chip_enabled=parse_bool_value(
            env_value(env, CHIP_AEC_ENABLED_ENV, "0", process_env=process_env),
            default=False,
        ),
        chip_aec_alignment=AlignmentHealth.from_env(
            {
                key: env_value(env, key, "", process_env=process_env)
                for key in ENV_KEYS
            }
        ),
    )


def mic_source_label(device: str) -> str:
    if not device:
        return "not configured"
    if device.startswith("udp:"):
        return f"UDP {device[4:]}"
    return device


def _direct_mic_configured(runtime: RuntimeAecEnv) -> bool:
    primary = runtime.primary_device
    return bool(
        primary
        and not primary.startswith("udp:")
        and not (primary == runtime.aec_device == "Array")
    )


def _chip_session_source(runtime: RuntimeAecEnv) -> str:
    return (
        "Chip AEC 210 beam via :9876"
        if runtime.chip_primary_leg == "chip_aec_210"
        else "Chip AEC 150 beam via :9876"
    )


# processing_mode, session_source, wake_legs, active profile.
_Engine = tuple[str, str, list[str], str]


def _chip_engine(runtime: RuntimeAecEnv) -> _Engine:
    return (
        "Chip-AEC",
        _chip_session_source(runtime),
        ["Primary chip beam"],
        PROFILE_XVF_CHIP_AEC,
    )


def _direct_mic_engine(runtime: RuntimeAecEnv) -> _Engine:
    return (
        "Direct mic",
        mic_source_label(runtime.primary_device),
        ["Direct mic"],
        PROFILE_DIRECT_MIC,
    )


def _wake_engine(
    runtime: RuntimeAecEnv,
    mic: MicProbe,
    *,
    aec_auto: bool,
    bridge_active: bool,
    chip_claimable: bool,
) -> _Engine | None:
    """The engine carrying the wake path right now, or None if none is.

    The single answer for every arm that names one — ready, direct,
    disclosed — so one box cannot report chip-AEC on one surface and direct on
    another from the same facts. ADR-0101 makes `disclosed_stale` a RUNNING
    state, so it may only be claimed on the same live evidence the other arms
    use: a chip beam on the bridge's carrier, or a real card.
    """

    if not aec_auto:
        return _direct_mic_engine(runtime)
    carrier = runtime.primary_device.startswith("udp:")
    if chip_claimable and runtime.chip_enabled and bridge_active and carrier:
        return _chip_engine(runtime)
    if (
        runtime.primary_device
        and not carrier
        # `Array` in both device keys is the never-configured default that
        # `_direct_mic_configured` rejects; a probed chip behind it is the
        # deliberate handover the reconciler makes with the bridge down.
        and (_direct_mic_configured(runtime) or mic.xvf_present)
    ):
        return _direct_mic_engine(runtime)
    return None


def _firmware_status(mic: MicProbe) -> dict[str, Any]:
    if mic.capture_channels is None:
        return {
            "state": "absent",
            "label": "not detected",
            "capture_channels": None,
            "recommended_channels": mic.recommended_channels,
        }
    if mic.capture_channels == mic.recommended_channels:
        return {
            "state": "ok",
            "label": f"{mic.capture_channels}-channel firmware",
            "capture_channels": mic.capture_channels,
            "recommended_channels": mic.recommended_channels,
        }
    return {
        "state": "warn",
        "label": f"{mic.capture_channels}-channel firmware",
        "capture_channels": mic.capture_channels,
        "recommended_channels": mic.recommended_channels,
    }


def build_audio_profile_status(
    runtime: RuntimeAecEnv,
    mic: MicProbe,
    *,
    bridge_active: bool,
    chip_available: bool,
) -> dict[str, Any]:
    """Classify observed runtime facts into status payloads.

    The returned `microphone` shape intentionally matches the historical
    `/aec.microphone` JSON object. `audio_profile` is additive and is the
    shared vocabulary future status surfaces should consume.
    """

    # A present XVF is managed: chip-AEC is what it asks for, whatever it ends
    # up running, so a disclosed fallback reads as chip-AEC-not-armed.
    managed_xvf = mic.xvf_present
    hardware_requested = chip_aec_requested(mic)
    direct_mic_configured = _direct_mic_configured(runtime)
    mic_variant = runtime.mic_variant or mic.variant_id
    mic_geometry = runtime.mic_geometry or mic.geometry
    chip_beam_plan = runtime.chip_beam_plan or mic.chip_beam_plan
    if mic.xvf_present:
        mic_name = runtime.mic_display_name or mic.display_name
    elif direct_mic_configured:
        mic_name = f"Direct mic ({runtime.primary_device})"
    elif mic.probe_error:
        mic_name = "Microphone status unavailable"
    else:
        mic_name = "No supported mic detected"

    warnings: list[str] = []
    configured_aec_device = (runtime.aec_device or "").strip()
    detected_aec_device = (mic.alsa_card_name or "").strip()
    aec_device_mismatch = bool(
        mic.xvf_present
        and configured_aec_device
        and detected_aec_device
        and configured_aec_device != detected_aec_device
    )
    aec_device_mismatch_reason = (
        f"configured AEC mic {configured_aec_device} does not match "
        f"detected XVF card {detected_aec_device}"
        if aec_device_mismatch else ""
    )

    alignment = runtime.chip_aec_alignment
    alignment_status = alignment.status
    alignment_permits_chip = alignment_status == STATUS_READY
    # A device mismatch means the bridge is not capturing the detected XVF, so
    # what arrives cannot be this mic's chip beam. The beam plan answers
    # whether chip-AEC may arm, not what the bridge is carrying, so it gates
    # the ready arm alone: a disclosed box keeps the armed chip legs the
    # reconciler left running under its disclosure.
    chip_claimable = bool(
        not aec_device_mismatch
        and (
            (chip_available and alignment_permits_chip)
            or alignment_status == STATUS_DISCLOSED_STALE
        )
    )
    running_engine = _wake_engine(
        runtime,
        mic,
        aec_auto=hardware_requested,
        bridge_active=bridge_active,
        chip_claimable=chip_claimable,
    )
    running_profile = running_engine[3] if running_engine is not None else None
    disclosed_engine = (
        running_engine
        if hardware_requested
        and alignment_status == STATUS_DISCLOSED_STALE
        else None
    )
    direct_engine = (
        running_engine
        if not managed_xvf
        and (not hardware_requested or running_profile == PROFILE_DIRECT_MIC)
        else None
    )
    chip_engine = (
        running_engine
        if alignment_permits_chip
        and running_profile == PROFILE_XVF_CHIP_AEC
        else None
    )

    profile_action = ""
    if (
        managed_xvf
        and alignment_status
        and alignment_status not in {STATUS_READY, STATUS_DISCLOSED_STALE}
    ):
        wake_legs: list[str]
        active_profile: str | None
        if running_engine is not None and running_profile == PROFILE_DIRECT_MIC:
            # A chip fault degrades to the direct mic (ADR-0450).
            processing_mode, session_source, wake_legs, active_profile = running_engine
        else:
            processing_mode = "Chip-AEC parked"
            session_source = "parked pending chip-AEC alignment"
            wake_legs = []
            active_profile = None
        profile_state = alignment_status
        profile_reason = (
            alignment.reason or "Managed XVF chip-AEC alignment is not ready."
        )
        profile_action = alignment.action
    elif disclosed_engine is not None:
        # ADR-0101: disclosed_stale is a RUNNING state — name the engine the
        # wake path actually has, and let the reconciler's own reason/action
        # say what chip-AEC lost. A disclosed box with no live engine keeps
        # the pending/waiting arms below: it is not running anything to claim.
        processing_mode, session_source, wake_legs, active_profile = disclosed_engine
        if alignment.action == ACTION_WAIT_FOR_OUTPUTD:
            # aec-init left the chip bypassed: no echo cancel until it re-runs.
            processing_mode = "Chip-AEC pending"
        profile_state = STATUS_DISCLOSED_STALE
        profile_reason = alignment.reason or "Chip-AEC is not fully armed."
        profile_action = alignment.action
    elif direct_engine is not None:
        processing_mode, session_source, wake_legs, active_profile = direct_engine
        profile_state = "disabled"
        profile_reason = "This mic has no chip AEC; it is captured directly."
    elif chip_engine is not None:
        processing_mode, session_source, wake_legs, active_profile = chip_engine
        profile_state = "active"
        profile_reason = "Chip-AEC runtime env is applied."
    else:
        processing_mode = "Chip-AEC pending" if hardware_requested else "Pending"
        session_source = "waiting for AEC runtime"
        wake_legs = []
        active_profile = None
        if aec_device_mismatch:
            profile_state = "pending" if bridge_active else "waiting_bridge"
            profile_reason = (
                "AEC bridge is not using the detected XVF card because "
                f"{aec_device_mismatch_reason}."
            )
        elif not bridge_active:
            profile_state = "waiting_bridge"
            profile_reason = "AEC bridge is not active yet."
        elif hardware_requested and not chip_available:
            # ADR-0101: unproven chip-AEC is a disclosure on a box that is
            # hearing and a refusal only on one that is not, so the state
            # follows the engine the wake path actually has.
            profile_reason = (
                "Chip-AEC needs a validated XVF3800 chip beam plan for "
                "the detected mic geometry."
            )
            profile_state = (
                "unavailable" if active_profile is None else STATUS_DISCLOSED_STALE
            )
        elif hardware_requested:
            profile_state = "pending"
            profile_reason = (
                "Hardware echo cancellation is selected; waiting for the "
                "reconciler to apply and verify commissioned chip-AEC."
            )
        else:
            profile_state = "pending"
            profile_reason = "Waiting for runtime state."

    if hardware_requested and not bridge_active:
        warnings.append("AEC bridge is not active yet.")
    if aec_device_mismatch:
        warnings.append(
            f"Configured AEC mic {configured_aec_device} does not match "
            f"detected XVF card {detected_aec_device}; run the reconciler "
            "to update derived mic state."
        )
    if hardware_requested and not chip_available:
        warnings.append(
            "Chip-AEC needs a validated XVF3800 chip beam plan for the "
            "detected mic geometry."
        )
    if (
        hardware_requested
        and chip_available
        and bridge_active
        and chip_engine is None
    ):
        warnings.append(
            "Chip-AEC is selected but the reconciler has not applied it yet."
        )
    if not mic.xvf_present and hardware_requested:
        warnings.append("XVF3800 mic is not detected.")
    if mic.probe_error:
        warnings.append(f"Microphone probe failed: {mic.probe_error}")

    audio_profile: dict[str, Any] = {
        "active": active_profile,
        "state": profile_state,
        "reason": profile_reason,
        "action": profile_action,
        # Structured decode of `action` against the writers' shared constant,
        # so UI surfaces gate on a boolean rather than matching prose.
        "commission_recommended": profile_action == ACTION_RECOMMISSION,
    }

    return {
        "audio_profile": audio_profile,
        "microphone": {
            "detected": mic.xvf_present or direct_mic_configured,
            "name": mic_name,
            "primary_device": runtime.primary_device,
            "aec_device": runtime.aec_device,
            "firmware": _firmware_status(mic),
            "processing_mode": processing_mode,
            "session_source": session_source,
            "wake_legs": wake_legs,
            "variant_id": mic_variant,
            "geometry": mic_geometry,
            "chip_beam_plan": chip_beam_plan,
            "warnings": warnings,
        },
    }


def probe_xvf_mic() -> MicProbe:
    """One cheap XVF snapshot: /proc/asound identity, no stream, no chip write.

    The only mic probe behind an audio-profile status (ADR-0233 rule 1) —
    /aec polls it every 3 s and jasper-doctor runs it per check, so it must
    stay total: any probe failure becomes a `probe_error` MicProbe, never an
    exception.
    """

    try:
        runtime_profile = xvf3800.detect_runtime_profile()
        return MicProbe(
            xvf_present=runtime_profile.present,
            capture_channels=runtime_profile.capture_channels,
            recommended_channels=xvf3800.RECOMMENDED_CAPTURE_CHANNELS,
            display_name=runtime_profile.display_name,
            alsa_card_name=runtime_profile.alsa_card_name,
            variant_id=runtime_profile.variant_id,
            geometry=runtime_profile.geometry,
            chip_beam_plan=runtime_profile.chip_beam_plan_id,
            chip_aec_supported=runtime_profile.chip_aec_supported,
        )
    except Exception as e:  # noqa: BLE001 - status must fail soft
        return MicProbe(
            xvf_present=False,
            capture_channels=None,
            probe_error=f"firmware probe failed: {e}",
        )


def audio_profile_status(
    runtime: RuntimeAecEnv,
    *,
    bridge_active: bool,
    mic: MicProbe | None = None,
) -> dict[str, Any]:
    """Probe the mic, then classify: the one audio-profile status reader.

    Both /aec and jasper-doctor consume this, so one box cannot answer the
    profile question two ways. Chip availability is not a parameter: since
    the probe owns `chip_aec_supported`, taking it separately is how the two
    copies could disagree.
    """

    if mic is None:
        mic = probe_xvf_mic()
    return build_audio_profile_status(
        runtime,
        mic,
        bridge_active=bridge_active,
        chip_available=mic.chip_aec_supported,
    )
