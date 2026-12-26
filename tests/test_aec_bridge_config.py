# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""AEC startup policy, microphone validation, and USB export selection."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from jasper.aec.bridge_config import (
    BridgeConfig,
    MicDeviceUnavailable,
    resolve_usb_mic_source,
    validate_mic_device,
)
from tests._sounddevice_stub import stub_sounddevice


def test_validate_mic_device_raises_before_bridge_starts(monkeypatch):
    """A missing XVF/Array device must fail before the bridge opens any
    audio endpoint at all."""
    sd_mod = MagicMock()
    sd_mod.query_devices.side_effect = ValueError(
        "No input device matching 'Array'"
    )
    stub_sounddevice(monkeypatch, sd_mod)

    with pytest.raises(MicDeviceUnavailable):
        validate_mic_device()

    sd_mod.query_devices.assert_called_once_with("Array", "input")


def test_a_speaker_with_no_gain_line_gets_6_db_of_mic_gain(monkeypatch):
    monkeypatch.delenv("JASPER_AEC_MIC_GAIN_DB", raising=False)
    assert BridgeConfig.from_env().mic_gain_db == 6.0


def test_usb_mic_leg_config_defaults_and_parses_env(monkeypatch):
    monkeypatch.delenv("JASPER_USB_MIC_LEG", raising=False)
    assert BridgeConfig.from_env().usb_mic_leg == "primary"

    monkeypatch.setenv("JASPER_USB_MIC_LEG", "raw0")
    assert BridgeConfig.from_env().usb_mic_leg == "raw0"

    # The primary chip leg is the beam plan's first leg.
    monkeypatch.setenv("JASPER_XVF_CHIP_BEAM_PLAN", "xvf_square_fixed_150_210")
    assert BridgeConfig.from_env().chip_aec_primary_leg == "chip_aec_150"


def test_usb_mic_source_resolves_primary_stale_and_raw_modes() -> None:
    from jasper.mics import xvf3800

    plan = xvf3800.SQUARE_FIXED_150_210_PLAN
    chip_primary = {
        "selection": "primary",
        "mode": "chip_aec",
        "leg": "chip_aec_150",
        "fallback_active": False,
    }
    assert resolve_usb_mic_source(
        "primary", plan=plan, chip_aec_primary_leg="chip_aec_150",
    ) == chip_primary
    assert resolve_usb_mic_source(
        "stale_plan_leg", plan=plan, chip_aec_primary_leg="chip_aec_150",
    ) == chip_primary
    assert resolve_usb_mic_source(
        "chip_aec_210", plan=plan, chip_aec_primary_leg="chip_aec_150",
    ) == {
        "selection": "chip_aec_210",
        "mode": "chip_aec",
        "leg": "chip_aec_210",
        "fallback_active": False,
    }
    assert resolve_usb_mic_source(
        "raw0", plan=plan, chip_aec_primary_leg="chip_aec_150",
    ) == {
        "selection": "raw0",
        "mode": "raw",
        "leg": "raw0",
        "fallback_active": False,
    }
    assert resolve_usb_mic_source(
        "raw0", plan=None, chip_aec_primary_leg="chip_aec_150",
    ) == chip_primary

