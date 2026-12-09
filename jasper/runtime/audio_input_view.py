# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""User-facing microphone settings view model.

This module is the translation boundary between the read-only ``/aec``
status payload and the ``/assistant/wake/`` page's microphone and echo
cards. It is side-effect-free so policy stays out of browser JavaScript.
"""
from __future__ import annotations

from typing import Any, Mapping

from jasper.runtime_config.audio_profile_state import (
    PROFILE_CUSTOM,
    PROFILE_DIRECT_MIC,
    PROFILE_XVF_CHIP_AEC,
)
from jasper.platform.json_fields import as_mapping as _mapping


def build_microphone_settings_view(status: Mapping[str, Any]) -> dict[str, Any]:
    """Build the backend-owned view contract for the microphone UI."""

    mic = _mapping(status.get("microphone"))
    profile = _mapping(status.get("audio_profile"))
    legs = _mapping(status.get("legs"))
    firmware_update = _mapping(status.get("firmware_update"))

    chip_capable = bool(_mapping(legs.get("chip_aec")).get("available"))
    mic_view = _mic_view(mic, chip_capable=chip_capable)
    if firmware_update:
        mic_view["firmware_update"] = dict(firmware_update)
    echo_view = _echo_view(
        mic_view=mic_view,
        profile=profile,
        bridge_active=bool(status.get("bridge_active")),
    )
    return {
        "schema_version": 1,
        "mic": mic_view,
        "echo": echo_view,
    }


def _mic_view(mic: Mapping[str, Any], *, chip_capable: bool) -> dict[str, Any]:
    detected = bool(mic.get("detected"))
    variant_id = str(mic.get("variant_id") or "")
    geometry = str(mic.get("geometry") or "")
    firmware = _mapping(mic.get("firmware"))
    firmware_label = str(firmware.get("label") or "unknown")

    if not detected:
        kind = "none"
        title = "No microphone detected"
        subtitle = "Connect a supported microphone before changing echo or wake input settings."
    elif variant_id.startswith("xvf3800"):
        kind = "xvf3800"
        title = str(mic.get("name") or "XVF3800 microphone")
        details = []
        if geometry:
            details.append(f"{geometry} geometry")
        if firmware_label:
            details.append(firmware_label)
        subtitle = " · ".join(details) if details else "XVF3800 detected"
    else:
        kind = "simple"
        title = str(mic.get("name") or "Microphone detected")
        subtitle = "Hardware echo cancellation is not available for this microphone."

    capabilities: list[str] = []
    if chip_capable:
        capabilities.append("hardware_aec")
    return {
        "detected": detected,
        "kind": kind,
        "title": title,
        "subtitle": subtitle,
        "variant_id": variant_id,
        "geometry": geometry,
        "firmware": dict(firmware),
        "chip_aec_capable": chip_capable,
        "chip_beam_plan": str(mic.get("chip_beam_plan") or ""),
        "capabilities": capabilities,
    }


def _echo_view(
    *,
    mic_view: Mapping[str, Any],
    profile: Mapping[str, Any],
    bridge_active: bool,
) -> dict[str, Any]:
    detected = bool(mic_view.get("detected"))
    selection = str(profile.get("selection") or "")
    requested = str(profile.get("requested") or "")
    active = str(profile.get("active") or "")
    state = str(profile.get("state") or "unknown")
    reason = str(profile.get("reason") or "")
    # The page renders its commission button on the same chip-AEC capability
    # fact, so drop the SSH remedy the button replaces only where that button
    # will be there to replace it. Doctor keeps the instruction either way.
    action = (
        ""
        if profile.get("commission_recommended") and mic_view.get("chip_aec_capable")
        else str(profile.get("action") or "")
    )
    managed_xvf = (
        mic_view.get("kind") == "xvf3800" and selection != PROFILE_CUSTOM
    )
    chip_selected = managed_xvf or requested == PROFILE_XVF_CHIP_AEC
    chip_active = active == PROFILE_XVF_CHIP_AEC
    direct_active = active == PROFILE_DIRECT_MIC or state == "disabled"
    chip_available = bool(mic_view.get("chip_aec_capable"))

    if not detected:
        mode = "no_mic"
        title = "No microphone detected"
        detail = "Echo cancellation will be available after a supported microphone is connected."
    elif chip_active:
        mode = "hardware_chip_aec"
        title = "Using microphone hardware echo cancellation"
        detail = "The XVF3800 chip is producing the voice stream."
    elif direct_active:
        mode = "direct_mic"
        title = "Using direct microphone input"
        detail = reason or "No echo cancellation bridge is active."
    elif chip_selected:
        # Only a box with no engine on the wake path is still waiting for one:
        # a managed XVF running a disclosed direct-mic fallback has settled
        # (ADR-0450), and its disclosure rides reason/action.
        mode = "hardware_chip_aec_pending"
        title = "Hardware echo cancellation is selected"
        detail = reason or "Waiting for the reconciler to apply the hardware AEC path."
    else:
        mode = "pending"
        title = "Microphone input is changing"
        detail = reason or "Waiting for runtime state to settle."

    return {
        "mode": mode,
        "title": title,
        "detail": detail,
        "action": action,
        "state": state,
        "bridge_active": bridge_active,
        "hardware": {
            "available": chip_available,
            "active": bool(chip_active),
            "selected": bool(chip_selected),
        },
    }
