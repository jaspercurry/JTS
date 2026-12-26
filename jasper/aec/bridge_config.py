# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Startup policy for the AEC bridge."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path

from jasper.platform.log_event import log_event
from jasper.aec.bridge_telemetry import (
    BRIDGE_STATS_PATH,
    BRIDGE_STATS_PATH_ENV,
    logger,
)
from jasper.usbsink.usb_mic import (
    INTENT_PATH as USB_MIC_INTENT_PATH,
    USB_MIC_LEG_KEY,
    USB_MIC_PRIMARY_LEG,
    USB_MIC_RAW_XVF_LEG,
    usb_mic_enabled,
)
from ..mics import xvf3800 as _mic_profile

# `sounddevice` is imported inside the device validator, not here: the doctor
# reads the constants below. tests/repo/test_lazy_imports.py pins it.

OUTPUTD_REF_UDP_HOST = "127.0.0.1"
OUTPUTD_REF_UDP_PORT = 9891
OUTPUTD_REF_ENDPOINT = f"{OUTPUTD_REF_UDP_HOST}:{OUTPUTD_REF_UDP_PORT}"
# The bridge's only reference source: outputd's final speaker monitor.
REF_SOURCE = "outputd_udp"

AEC_MIC_GAIN_DB_DEFAULT = "6"


@dataclass(frozen=True)
class BridgeConfig:
    mic_device: str
    mic_gain_db: float
    stall_restart_sec: int
    chip_beam_plan: _mic_profile.ChipBeamPlan | None
    chip_aec_primary_leg: str
    chip_reference_pcm: str
    mic_variant: str
    emit_usb_host_mic: bool
    usb_mic_leg: str
    bridge_stats_path: Path

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        chip_beam_plan = _mic_profile.chip_beam_plan_from_env(os.environ)
        return cls(
            mic_device=os.environ.get(
                _mic_profile.AEC_MIC_DEVICE_ENV,
                _mic_profile.alsa_card_name(),
            ),
            mic_gain_db=float(os.environ.get("JASPER_AEC_MIC_GAIN_DB", AEC_MIC_GAIN_DB_DEFAULT)),
            stall_restart_sec=int(float(os.environ.get("JASPER_AEC_STALL_RESTART_SEC", "5"))),
            chip_beam_plan=chip_beam_plan,
            chip_aec_primary_leg=_chip_aec_primary_leg(chip_beam_plan),
            chip_reference_pcm=os.environ.get("JASPER_OUTPUTD_CHIP_REF_PCM", "").strip(),
            mic_variant=os.environ.get("JASPER_XVF_VARIANT", "unknown"),
            emit_usb_host_mic=usb_mic_enabled(USB_MIC_INTENT_PATH),
            usb_mic_leg=(
                os.environ.get(USB_MIC_LEG_KEY, USB_MIC_PRIMARY_LEG).strip()
                or USB_MIC_PRIMARY_LEG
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
    """Turn the configured selector into the physical stream being emitted."""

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
    return plan.leg_tokens[0] if plan and plan.legs else "chip_aec_150"


def validate_mic_device(config: BridgeConfig | None = None) -> None:
    """Missing hardware must fail before the reference thread and its UDP socket
    start."""
    import sounddevice as sd  # Pi-side dep, lazy — see module top.

    config = config or BridgeConfig.from_env()
    try:
        sd.query_devices(config.mic_device, "input")
    except Exception as e:  # noqa: BLE001
        raise MicDeviceUnavailable(
            f"mic device {config.mic_device!r} unavailable: {e}"
        ) from e
