# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Audio profile classification for `/aec`, `/assistant/wake/` and `jasper-doctor`.

Read-only: it opens no audio device, calls no systemd, writes no env file and never
touches the XVF chip. `probe_xvf_mic` reads /proc/asound identity only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, NamedTuple

from jasper.chip_aec.health import (
    ACTION_RECOMMISSION, ENV_KEYS, STATUS_DISCLOSED_STALE, STATUS_READY,
    AlignmentHealth,
)
from jasper.platform.env_load import parse_bool_value
from jasper.mics import xvf3800
from jasper.mics.xvf3800 import AEC_MIC_DEVICE_ENV, CHIP_AEC_ENABLED_ENV


# The `/aec` `audio_profile.active` values: the engine on the wake path.
PROFILE_XVF_CHIP_AEC = "xvf_chip_aec"
PROFILE_DIRECT_MIC = "direct_mic"


@dataclass(frozen=True)
class RuntimeAecEnv:
    """Reconciler-applied runtime env read from `/etc/jasper/jasper.env`."""

    primary_device: str = "Array"
    aec_device: str = "Array"
    mic_variant: str = ""
    mic_geometry: str = ""
    mic_display_name: str = ""
    chip_beam_plan: str = ""
    chip_enabled: bool = False
    chip_aec_alignment: AlignmentHealth = AlignmentHealth("")


@dataclass(frozen=True)
class MicProbe:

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


def env_value(
    env: Mapping[str, str],
    key: str,
    default: str = "",
    *,
    process_env: Mapping[str, str] | None = None,
) -> str:
    """`env` first, then `process_env`: a long-lived daemon passes a freshly parsed
    env file, because its `os.environ` is stale after a reconcile.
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


class _Engine(NamedTuple):
    mode: str
    source: str
    profile: str | None


_CHIP_ENGINE = _Engine("Chip-AEC", "Chip AEC 150 beam via :9876", PROFILE_XVF_CHIP_AEC)
_NO_BEAM_PLAN = (
    "Chip-AEC needs a validated XVF3800 chip beam plan for the detected mic geometry."
)


def _direct_mic_engine(runtime: RuntimeAecEnv) -> _Engine:
    return _Engine("Direct mic", mic_source_label(runtime.primary_device), PROFILE_DIRECT_MIC)


def _wake_engine(
    runtime: RuntimeAecEnv, *, bridge_active: bool, chip_claimable: bool,
) -> _Engine | None:
    """The engine carrying the wake path of an XVF box right now, or None if none is.

    ADR-0101 makes `disclosed_stale` a RUNNING state, so it is claimed only on live
    evidence: a chip beam on the bridge's carrier, or a real card.
    """

    carrier = runtime.primary_device.startswith("udp:")
    if chip_claimable and runtime.chip_enabled and bridge_active and carrier:
        return _CHIP_ENGINE
    if runtime.primary_device and not carrier:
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


def _classify(
    runtime: RuntimeAecEnv,
    mic: MicProbe,
    *,
    bridge_active: bool,
    chip_available: bool,
    card_mismatch: str,
) -> tuple[_Engine, str, str, str]:
    """(engine on the wake path, state, reason, action). First match wins."""

    if not mic.xvf_present:
        return (
            _direct_mic_engine(runtime), "disabled",
            "This mic has no chip AEC; it is captured directly.", "",
        )
    alignment = runtime.chip_aec_alignment
    status = alignment.status
    stale = status == STATUS_DISCLOSED_STALE
    # A device mismatch means the bridge is not capturing the detected XVF. The
    # beam plan says whether chip-AEC may arm, not what the bridge is carrying, so
    # it gates the ready arm alone.
    engine = _wake_engine(
        runtime,
        bridge_active=bridge_active,
        chip_claimable=not card_mismatch
        and (stale or (chip_available and alignment.echo_cancelling)),
    )
    direct = engine is not None and engine.profile == PROFILE_DIRECT_MIC
    pending = _Engine("Chip-AEC pending", "waiting for AEC runtime", None)
    if status and status != STATUS_READY and not stale:
        # A chip fault degrades to the direct mic (ADR-0450).
        return (
            engine if engine is not None and direct
            else _Engine("Chip-AEC parked", "parked pending chip-AEC alignment", None),
            status,
            alignment.reason or "Managed XVF chip-AEC alignment is not ready.",
            alignment.action,
        )
    if stale and engine is not None:
        # ADR-0101: disclosed_stale is a RUNNING state, so name the engine the wake
        # path has; the reconciler's reason/action say what chip-AEC lost.
        if not direct and not alignment.echo_cancelling:
            engine = engine._replace(mode=pending.mode)
        return (
            engine, status,
            alignment.reason or "Chip-AEC is not fully armed.", alignment.action,
        )
    if engine is not None and not direct:
        return engine, "active", "Chip-AEC runtime env is applied.", ""
    if card_mismatch:
        return (
            pending, "pending" if bridge_active else "waiting_bridge",
            f"AEC bridge is not using the detected XVF card because {card_mismatch}.", "",
        )
    if not bridge_active:
        return pending, "waiting_bridge", "AEC bridge is not active yet.", ""
    if not chip_available:
        return pending, "unavailable", _NO_BEAM_PLAN, ""
    return (
        pending, "pending",
        "Hardware echo cancellation is selected; waiting for the reconciler to apply "
        "and verify commissioned chip-AEC.", "",
    )


def build_audio_profile_status(
    runtime: RuntimeAecEnv,
    mic: MicProbe,
    *,
    bridge_active: bool,
    chip_available: bool,
) -> dict[str, Any]:
    """Classify observed runtime facts into the `/aec` `audio_profile` and
    `microphone` objects."""

    direct_mic_configured = _direct_mic_configured(runtime)
    if mic.xvf_present:
        mic_name = runtime.mic_display_name or mic.display_name
    elif direct_mic_configured:
        mic_name = f"Direct mic ({runtime.primary_device})"
    elif mic.probe_error:
        mic_name = "Microphone status unavailable"
    else:
        mic_name = "No supported mic detected"

    configured, detected = runtime.aec_device.strip(), mic.alsa_card_name.strip()
    card_mismatch = (
        f"configured AEC mic {configured} does not match detected XVF card {detected}"
        if mic.xvf_present and configured and detected and configured != detected
        else ""
    )
    engine, state, reason, action = _classify(
        runtime,
        mic,
        bridge_active=bridge_active,
        chip_available=chip_available,
        card_mismatch=card_mismatch,
    )
    echo_cancelling = (
        runtime.chip_aec_alignment.echo_cancelling
        and engine.profile == PROFILE_XVF_CHIP_AEC
    )

    warnings: list[str] = []
    if mic.xvf_present and not bridge_active:
        warnings.append("AEC bridge is not active yet.")
    if card_mismatch:
        warnings.append(
            f"The {card_mismatch}; run the reconciler to update derived mic state."
        )
    if mic.xvf_present and not chip_available:
        warnings.append(_NO_BEAM_PLAN)
    if mic.xvf_present and chip_available and bridge_active and not echo_cancelling:
        warnings.append(
            "Chip-AEC is selected but the reconciler has not applied it yet."
        )
    if mic.probe_error:
        warnings.append(f"Microphone probe failed: {mic.probe_error}")

    return {
        "audio_profile": {
            "active": engine.profile,
            "state": state,
            "reason": reason,
            "action": action,
            # A boolean, so UI surfaces don't match prose.
            "commission_recommended": action == ACTION_RECOMMISSION,
            "echo_cancelling": echo_cancelling,
        },
        "microphone": {
            "detected": mic.xvf_present or direct_mic_configured,
            "name": mic_name,
            "firmware": _firmware_status(mic),
            "processing_mode": engine.mode,
            "session_source": engine.source,
            "variant_id": runtime.mic_variant or mic.variant_id,
            "geometry": runtime.mic_geometry or mic.geometry,
            "chip_beam_plan": runtime.chip_beam_plan or mic.chip_beam_plan,
            "warnings": warnings,
        },
    }


def probe_xvf_mic() -> MicProbe:
    """/proc/asound identity: no stream, no chip write.

    /aec polls it every 3 s and jasper-doctor runs it per check, so any probe
    failure becomes a `probe_error` MicProbe, never an exception.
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
    """Probe the mic, then classify. Both /aec and jasper-doctor read this
    (ADR-0233)."""

    if mic is None:
        mic = probe_xvf_mic()
    return build_audio_profile_status(
        runtime,
        mic,
        bridge_active=bridge_active,
        chip_available=mic.chip_aec_supported,
    )
