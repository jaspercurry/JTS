# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from jasper.runtime.audio_input_view import build_microphone_settings_view


def _base_status() -> dict:
    return {
        "bridge_active": True,
        "audio_profile": {
            "selection": "xvf_chip_aec",
            "requested": "xvf_chip_aec",
            "active": "xvf_chip_aec",
            "state": "active",
            "reason": "Chip-AEC runtime env is applied.",
        },
        "legs": {
            "raw": {"configured": False},
            "dtln": {"configured": False},
            "chip_aec": {"configured": True, "available": True},
        },
        "microphone": {
            "detected": True,
            "name": "Legacy square/circular XVF3800 USB 6-channel",
            "firmware": {"state": "ok", "label": "6-channel firmware"},
            "processing_mode": "Chip-AEC",
            "wake_legs": ["Primary chip beam", "Chip AEC 150", "Chip AEC 210"],
            "variant_id": "xvf3800_legacy_square_6ch",
            "geometry": "square",
            "chip_beam_plan": "xvf_square_fixed_150_210",
            "warnings": [],
        },
        "wake_word": {"label": "Jarvis", "pronunciation": "Say Jarvis"},
        "threshold": 0.3,
    }


def test_chip_aec_status_becomes_simple_hardware_echo_view() -> None:
    view = build_microphone_settings_view(_base_status())

    assert view["mic"]["kind"] == "xvf3800"
    assert view["mic"]["chip_aec_capable"] is True
    assert view["echo"]["mode"] == "hardware_chip_aec"
    assert view["echo"]["hardware"] == {
        "available": True, "active": True, "selected": True,
    }
    assert set(view) == {"schema_version", "mic", "echo"}


def test_no_mic_reads_as_no_mic() -> None:
    status = _base_status()
    status["audio_profile"] = {
        "selection": "direct_mic",
        "requested": "direct_mic",
        "active": "direct_mic",
        "state": "disabled",
    }
    status["microphone"] = {
        "detected": False,
        "firmware": {"state": "absent", "label": "not detected"},
        "warnings": ["XVF3800 mic is not detected."],
    }
    status["legs"]["chip_aec"] = {"configured": False, "available": False}

    view = build_microphone_settings_view(status)

    assert view["mic"]["kind"] == "none"
    assert view["echo"]["mode"] == "no_mic"


def test_xvf_without_chip_plan_reads_as_direct_mic() -> None:
    status = _base_status()
    status["bridge_active"] = False
    status["audio_profile"] = {
        "selection": "auto",
        "requested": "xvf_chip_aec",
        "active": "direct_mic",
        "state": "disclosed_stale",
        "reason": "mic has no validated production chip-AEC beam plan",
        "action": "Run sudo jasper-aec-commission",
        "commission_recommended": True,
    }
    status["legs"] = {
        "raw": {"configured": False},
        "dtln": {"configured": False},
        "chip_aec": {"configured": False, "available": False},
    }
    status["microphone"].update({
        "name": "ReSpeaker Flex XVF3800 LINEAR-4 16 kHz 6-channel",
        "processing_mode": "Direct mic",
        "variant_id": "xvf3800_flex_linear_6ch",
        "geometry": "linear",
        "chip_beam_plan": "",
        "wake_legs": ["Direct mic"],
    })

    view = build_microphone_settings_view(status)

    assert view["mic"]["kind"] == "xvf3800"
    assert view["mic"]["chip_aec_capable"] is False
    # ADR-0450: no chip beam plan means the direct mic, disclosed.
    assert view["echo"]["mode"] == "direct_mic"
    assert view["echo"]["state"] == "disclosed_stale"
    assert view["echo"]["hardware"]["available"] is False
    # No capable array means no commission button, so the SSH remedy is the
    # only remedy this box has and it survives on the web wire.
    assert view["echo"]["action"] == "Run sudo jasper-aec-commission"


def test_capable_array_drops_the_ssh_remedy_its_own_button_replaces() -> None:
    status = _base_status()
    status["audio_profile"].update({
        "action": "Run sudo jasper-aec-commission",
        "commission_recommended": True,
    })

    view = build_microphone_settings_view(status)

    assert view["mic"]["chip_aec_capable"] is True
    assert view["echo"]["action"] == ""


def test_a_two_channel_xvf_discloses_its_direct_mic() -> None:
    status = _base_status()
    status["bridge_active"] = False
    status["audio_profile"] = {
        "selection": "auto",
        "requested": "xvf_chip_aec",
        "active": "direct_mic",
        "state": "disclosed_stale",
        "reason": "echo cancellation unavailable until DFU flash to 6-channel firmware",
        "action": "Re-flash the XVF to 6-channel firmware",
    }
    status["microphone"].update({
        "processing_mode": "Direct mic",
        "wake_legs": ["Direct mic"],
        "firmware": {"state": "warn", "label": "2-channel firmware"},
    })

    view = build_microphone_settings_view(status)

    assert view["echo"]["mode"] == "direct_mic"
    assert view["echo"]["state"] == "disclosed_stale"
    assert view["echo"]["action"] == "Re-flash the XVF to 6-channel firmware"


def test_another_microphone_reads_as_direct_with_no_hardware_aec() -> None:
    status = _base_status()
    status["audio_profile"] = {
        "selection": "direct_mic",
        "requested": "direct_mic",
        "active": "direct_mic",
        "state": "disabled",
    }
    status["microphone"].update({
        "name": "USB microphone",
        "variant_id": "generic_usb_mic",
        "geometry": "",
        "chip_beam_plan": "",
    })

    status["legs"]["chip_aec"] = {"configured": False, "available": False}

    view = build_microphone_settings_view(status)

    assert view["mic"]["kind"] == "simple"
    assert view["mic"]["chip_aec_capable"] is False
    assert view["echo"]["mode"] == "direct_mic"
