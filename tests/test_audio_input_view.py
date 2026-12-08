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
        "software_aec3": {
            "configured": False,
            "active": False,
            "bypassed": True,
            "reason": "Chip-AEC profile selected.",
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


def _choice(view: dict, profile: str) -> dict:
    for choice in view["echo"]["choices"]:
        if choice["profile"] == profile:
            return choice
    raise AssertionError(f"missing choice for {profile}")


def test_chip_aec_status_becomes_simple_hardware_echo_view() -> None:
    view = build_microphone_settings_view(_base_status())

    assert view["mic"]["kind"] == "xvf3800"
    assert view["mic"]["chip_aec_capable"] is True
    assert view["echo"]["mode"] == "hardware_chip_aec"
    assert "hardware echo cancellation" in view["echo"]["title"].lower()
    assert view["echo"]["software_aec3"]["bypassed"] is True
    assert _choice(view, "xvf_chip_aec")["selected"] is True
    assert _choice(view, "xvf_chip_aec")["enabled"] is True
    assert view["fusion"]["summary"] == "Default hardware beam fusion"
    assert view["fusion"]["wake_legs"] == [
        "Primary chip beam",
        "Chip AEC 150",
        "Chip AEC 210",
    ]


def test_no_mic_disables_echo_choices() -> None:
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
    status["software_aec3"] = {
        "configured": False,
        "active": False,
        "bypassed": False,
    }

    view = build_microphone_settings_view(status)

    assert view["mic"]["kind"] == "none"
    assert view["echo"]["mode"] == "no_mic"
    assert all(not choice["enabled"] for choice in view["echo"]["choices"])


def test_xvf_without_chip_plan_reads_as_direct_mic_with_the_chip_choice_shut() -> None:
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
    status["software_aec3"] = {
        "configured": False,
        "active": False,
        "bypassed": False,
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
    hardware = _choice(view, "xvf_chip_aec")
    assert hardware["visible"] is True
    assert hardware["enabled"] is False
    assert hardware["status"] == "unavailable"
    assert _choice(view, "auto")["selected"] is True
    # No capable array means no commission button, so the SSH remedy is the
    # only remedy this box has and it survives on the web wire.
    assert view["echo"]["action"] == "Run sudo jasper-aec-commission"
    assert view["advanced"] == {}


def test_capable_array_drops_the_ssh_remedy_its_own_button_replaces() -> None:
    status = _base_status()
    status["audio_profile"].update({
        "action": "Run sudo jasper-aec-commission",
        "commission_recommended": True,
    })

    view = build_microphone_settings_view(status)

    assert view["mic"]["chip_aec_capable"] is True
    assert view["echo"]["action"] == ""


def test_a_disclosed_direct_mic_xvf_reads_as_running_without_bridge_streams() -> None:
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
    assert all(
        toggle["enabled"] is False for toggle in view["fusion"]["toggles"]
    )


def test_direct_mic_view_keeps_no_aec_danger_choice_visible() -> None:
    status = _base_status()
    status["audio_profile"] = {
        "selection": "direct_mic",
        "requested": "direct_mic",
        "active": "direct_mic",
        "state": "disabled",
    }
    status["software_aec3"] = {
        "configured": False,
        "active": False,
        "bypassed": False,
    }
    status["microphone"].update({
        "name": "USB microphone",
        "variant_id": "generic_usb_mic",
        "geometry": "",
        "chip_beam_plan": "",
    })

    view = build_microphone_settings_view(status)
    direct = _choice(view, "direct_mic")

    assert view["echo"]["mode"] == "direct_mic"
    assert direct["selected"] is True
    assert direct["danger"] is True
    assert all(not toggle["enabled"] for toggle in view["fusion"]["toggles"])
    assert {
        toggle["disabled_reason"]
        for toggle in view["fusion"]["toggles"]
    } == {"Advanced wake streams require the AEC bridge."}
