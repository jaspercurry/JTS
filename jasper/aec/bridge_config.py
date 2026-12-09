# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Startup policy for the AEC bridge."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path

from jasper.playback_state import wake_legs
from jasper.service_state.wake_ports import DEFAULT_AEC_UDP_HOST as OUT_HOST
from jasper.platform.log_event import log_event
from jasper.aec.bridge_telemetry import (
    BRIDGE_STATS_PATH,
    BRIDGE_STATS_PATH_ENV,
    logger,
)
from jasper.audio_routes.usb_mic import (
    INTENT_PATH as USB_MIC_INTENT_PATH,
    USB_HOST_MIC_UDP_PORT,
    USB_MIC_LEG_KEY,
    USB_MIC_PRIMARY_LEG,
    USB_MIC_RAW_XVF_LEG,
    usb_mic_enabled,
)
from ..mics import xvf3800 as _mic_profile

# `sounddevice` is imported inside the device validator, not here: the doctor
# reads the env keys below. tests/test_lazy_imports.py pins it.

def leg_default_port(token: str) -> int:
    return wake_legs.by_token(token).udp_port


OUTPUTD_REF_UDP_HOST = "127.0.0.1"
OUTPUTD_REF_UDP_PORT = 9891
# The bridge's only reference source: outputd's final speaker monitor.
REF_SOURCE = "outputd_udp"

# The env keys the reconciler writes for the above; this bridge is the
# only reader, so the value defaults and the key names live in one place.
OUTPUTD_REF_UDP_HOST_ENV = "JASPER_AEC_OUTPUTD_REF_UDP_HOST"
OUTPUTD_REF_UDP_PORT_ENV = "JASPER_AEC_OUTPUTD_REF_UDP_PORT"
AEC_MIC_GAIN_DB_DEFAULT = "0"
CAPTURE_LATENCY_MAX_SECONDS = 0.25


@dataclass(frozen=True)
class BridgeConfig:
    mic_device: str
    capture_latency: str
    mic_gain_db: float
    stall_restart_sec: int
    stall_drip_max_windows: int
    debug_record_dir: str
    chip_beam_plan: _mic_profile.ChipBeamPlan | None
    chip_aec_primary_leg: str
    chip_reference_pcm: str
    mic_variant: str
    mic_geometry: str
    out_host: str
    out_port: int
    out_port_raw0: int
    out_port_chip_aec_150: int
    out_port_chip_aec_210: int
    emit_chip_aec_150: bool
    emit_chip_aec_210: bool
    out_port_usb_host_mic: int
    emit_usb_host_mic: bool
    usb_mic_leg: str
    outputd_ref_udp_host: str
    outputd_ref_udp_port: int
    bridge_stats_path: Path

    @classmethod
    def from_env(
        cls,
        *,
        logger_: logging.Logger | None = None,
    ) -> "BridgeConfig":
        log = logger_ or logger

        def _env_leg_port(env_var: str, token: str) -> int:
            return int(os.environ.get(env_var, str(leg_default_port(token))))

        chip_beam_plan = _mic_profile.chip_beam_plan_from_env(os.environ)
        capture_latency = os.environ.get("JASPER_AEC_CAPTURE_LATENCY", "").strip()
        if capture_latency and capture_latency.lower() != "low":
            try:
                capture_latency_seconds = float(capture_latency)
            except ValueError:
                capture_latency_seconds = 0.0
            if (
                not math.isfinite(capture_latency_seconds)
                or capture_latency_seconds <= 0
                or capture_latency_seconds > CAPTURE_LATENCY_MAX_SECONDS
            ):
                log_event(
                    log,
                    "aec.capture_latency_invalid",
                    value=capture_latency,
                    fallback="default",
                    level=logging.WARNING,
                )
                capture_latency = ""

        return cls(
            mic_device=os.environ.get(
                _mic_profile.AEC_MIC_DEVICE_ENV,
                _mic_profile.alsa_card_name(),
            ),
            capture_latency=capture_latency.lower(),
            mic_gain_db=float(os.environ.get("JASPER_AEC_MIC_GAIN_DB", AEC_MIC_GAIN_DB_DEFAULT)),
            stall_restart_sec=int(float(os.environ.get("JASPER_AEC_STALL_RESTART_SEC", "5"))),
            stall_drip_max_windows=int(os.environ.get("JASPER_AEC_STALL_DRIP_MAX_WINDOWS", "3")),
            debug_record_dir=os.environ.get("JASPER_AEC_DEBUG_RECORD_DIR", "").strip(),
            chip_beam_plan=chip_beam_plan,
            chip_aec_primary_leg=_chip_aec_primary_leg(chip_beam_plan),
            chip_reference_pcm=os.environ.get("JASPER_OUTPUTD_CHIP_REF_PCM", "").strip(),
            mic_variant=os.environ.get("JASPER_XVF_VARIANT", "unknown"),
            mic_geometry=os.environ.get("JASPER_XVF_GEOMETRY", "unknown"),
            out_host=os.environ.get("JASPER_AEC_UDP_HOST", OUT_HOST),
            out_port=_env_leg_port("JASPER_AEC_UDP_PORT", "on"),
            out_port_raw0=_env_leg_port("JASPER_AEC_UDP_PORT_RAW0", "raw0"),
            out_port_chip_aec_150=_env_leg_port(
                "JASPER_AEC_UDP_PORT_CHIP_AEC_150",
                "chip_aec_150",
            ),
            out_port_chip_aec_210=_env_leg_port(
                "JASPER_AEC_UDP_PORT_CHIP_AEC_210",
                "chip_aec_210",
            ),
            emit_chip_aec_150=bool(
                os.environ.get("JASPER_MIC_DEVICE_CHIP_AEC_150", "").strip()
            ),
            emit_chip_aec_210=bool(
                os.environ.get("JASPER_MIC_DEVICE_CHIP_AEC_210", "").strip()
            ),
            # Product wiring, not an operator knob: the relay owns the paired
            # listener constant and accessories are regression-guarded from it.
            out_port_usb_host_mic=USB_HOST_MIC_UDP_PORT,
            emit_usb_host_mic=usb_mic_enabled(
                os.environ.get("JASPER_USB_MIC_INTENT_PATH", USB_MIC_INTENT_PATH)
            ),
            usb_mic_leg=(
                os.environ.get(USB_MIC_LEG_KEY, USB_MIC_PRIMARY_LEG).strip()
                or USB_MIC_PRIMARY_LEG
            ),
            outputd_ref_udp_host=os.environ.get(
                OUTPUTD_REF_UDP_HOST_ENV,
                OUTPUTD_REF_UDP_HOST,
            ),
            outputd_ref_udp_port=int(
                os.environ.get(
                    OUTPUTD_REF_UDP_PORT_ENV,
                    str(OUTPUTD_REF_UDP_PORT),
                )
            ),
            bridge_stats_path=Path(os.environ.get(
                BRIDGE_STATS_PATH_ENV,
                str(BRIDGE_STATS_PATH),
            )),
        )


class MicDeviceUnavailable(RuntimeError):
    """The configured PortAudio mic device is not currently present."""


def resolve_usb_mic_source(
    requested: str,
    *,
    plan: _mic_profile.ChipBeamPlan | None,
    chip_aec_primary_leg: str,
) -> dict[str, object]:
    """Resolve the configured selector to the physical stream being emitted."""

    allowed = {USB_MIC_PRIMARY_LEG, *(plan.leg_tokens if plan else ())}
    if plan is not None:
        allowed.add(USB_MIC_RAW_XVF_LEG)
    selection = requested if requested in allowed else USB_MIC_PRIMARY_LEG
    if selection != requested:
        log_event(
            logger,
            "usb_mic.leg_invalid",
            value=repr(requested),
            fallback=USB_MIC_PRIMARY_LEG,
            beam_plan=plan.plan_id if plan else "none",
            level=logging.WARNING,
        )
    if selection == USB_MIC_RAW_XVF_LEG:
        return {
            "selection": selection,
            "mode": "raw",
            "leg": USB_MIC_RAW_XVF_LEG,
            "fallback_active": False,
        }
    return {
        "selection": selection,
        "mode": "chip_aec",
        "leg": (
            chip_aec_primary_leg
            if selection == USB_MIC_PRIMARY_LEG
            else selection
        ),
        "fallback_active": False,
    }


def _chip_aec_primary_leg(
    plan: _mic_profile.ChipBeamPlan | None,
) -> str:
    allowed = set(plan.leg_tokens if plan else ("chip_aec_150", "chip_aec_210"))
    fallback = next(iter(plan.leg_tokens), "chip_aec_150") if plan else "chip_aec_150"
    value = os.environ.get(
        _mic_profile.CHIP_AEC_PRIMARY_LEG_ENV, fallback,
    ).strip()
    if value in allowed:
        return value
    log_event(
        logger,
        "aec.primary_leg_invalid",
        value=repr(value),
        fallback=fallback,
        level=logging.WARNING,
    )
    return fallback


def validate_mic_device(config: BridgeConfig | None = None) -> None:
    """Fail before opening the far-end reference if the mic is absent.

    Ordering matters: missing hardware must fail before the reference thread
    and its UDP socket start.
    """
    import sounddevice as sd  # Pi-side dep, lazy — see module top.

    config = config or BridgeConfig.from_env()
    try:
        sd.query_devices(config.mic_device, "input")
    except Exception as e:  # noqa: BLE001
        raise MicDeviceUnavailable(
            f"mic device {config.mic_device!r} unavailable: {e}"
        ) from e
