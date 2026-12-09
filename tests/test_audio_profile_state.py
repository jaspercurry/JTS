# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import pytest

from jasper.chip_aec.health import ACTION_RECOMMISSION, AlignmentHealth
from jasper.runtime_config.audio_profile_state import (
    MicProbe,
    RuntimeAecEnv,
    build_audio_profile_status,
    runtime_env_from_mapping,
)


def test_runtime_env_from_mapping_prefers_fresh_env_file_over_process_env():
    runtime = runtime_env_from_mapping(
        {"JASPER_AEC_CHIP_AEC_ENABLED": "1"},
        process_env={"JASPER_AEC_CHIP_AEC_ENABLED": "0"},
    )

    assert runtime.chip_enabled is True


_READY = AlignmentHealth("ready")
_READY_CHIP_RUNTIME = RuntimeAecEnv(
    primary_device="udp:9876",
    chip_enabled=True,
    chip_aec_alignment=_READY,
)
_MANAGED_XVF = MicProbe(xvf_present=True, capture_channels=6, recommended_channels=6)
_MISMATCHED_XVF = MicProbe(
    xvf_present=True,
    capture_channels=6,
    recommended_channels=6,
    alsa_card_name="Array",
    variant_id="xvf3800_legacy_square_6ch",
    geometry="square",
    chip_beam_plan="xvf_square_fixed_150_210",
)
_NO_MIC = MicProbe(xvf_present=False, capture_channels=None)


def _disclosed_runtime(**kwargs) -> RuntimeAecEnv:
    return RuntimeAecEnv(
        chip_aec_alignment=AlignmentHealth(
            "disclosed_stale",
            "output DAC has no codified chip-AEC calibration",
            "Run sudo jasper-aec-commission",
        ),
        **kwargs,
    )


_STATUS_CASES = {
    "chip-aec-active": {
        "exact_profile": {
            "active": "xvf_chip_aec",
            "state": "active", "reason": "Chip-AEC runtime env is applied.",
            "action": "", "commission_recommended": False,
            "echo_cancelling": True,
        },
        "equals": {"microphone": {
            "processing_mode": "Chip-AEC",
            "wake_legs": ["Primary chip beam"], "warnings": [],
        }},
    },
    "managed-xvf-fault-parks": {
        "runtime": RuntimeAecEnv(
            primary_device="udp:9876", chip_enabled=False,
            chip_aec_alignment=AlignmentHealth(
                "fault",
                "chip-AEC bridge failed after alignment reapply",
                "Inspect jasper-aec-bridge, then run the reconciler",
            ),
        ),
        "equals": {
            "audio_profile": {
                "active": None, "state": "fault",
                "action": "Inspect jasper-aec-bridge, then run the reconciler",
            },
            "microphone": {"processing_mode": "Chip-AEC parked"},
        },
    },
    "managed-xvf-fault-runs-the-direct-mic": {
        # ADR-0450: a chip fault with the mic present goes direct.
        "runtime": RuntimeAecEnv(
            primary_device="Array", aec_device="Array", chip_enabled=False,
            chip_aec_alignment=AlignmentHealth("fault", "bridge failed", "x"),
        ),
        "bridge_active": False,
        "equals": {
            "audio_profile": {"state": "fault", "active": "direct_mic"},
            "microphone": {
                "processing_mode": "Direct mic", "wake_legs": ["Direct mic"],
            },
        },
    },
    "saved-aec-card-is-stale": {
        "runtime": RuntimeAecEnv(
            primary_device="udp:9876", aec_device="L16K6Ch", chip_enabled=False,
        ),
        "mic": _MISMATCHED_XVF, "bridge_active": False,
        "equals": {"audio_profile": {"state": "waiting_bridge"}},
        "contains": {
            ("audio_profile", "reason"): (
                "configured AEC mic L16K6Ch", "detected XVF card Array",
            ),
            ("microphone", "warnings"): (
                "Configured AEC mic L16K6Ch", "detected XVF card Array",
                "run the reconciler",
            ),
        },
    },
    "detected-aec-card-must-match": {
        "runtime": RuntimeAecEnv(
            primary_device="udp:9876", aec_device="L16K6Ch",
            chip_enabled=True, chip_aec_alignment=_READY,
        ),
        "mic": _MISMATCHED_XVF,
        "equals": {
            "audio_profile": {"active": None, "state": "pending"},
            "microphone": {"processing_mode": "Chip-AEC pending", "wake_legs": []},
        },
        "contains": {("microphone", "warnings"): ("Configured AEC mic L16K6Ch",)},
    },
    "another-mic-is-the-direct-mic": {
        "runtime": RuntimeAecEnv(
            primary_device="USB PnP Sound Device", aec_device="Array",
        ),
        "mic": _NO_MIC, "bridge_active": False, "chip_available": False,
        "equals": {
            "audio_profile": {"active": "direct_mic", "state": "disabled"},
            "microphone": {
                "detected": True, "name": "Direct mic (USB PnP Sound Device)",
            },
        },
    },
    "disclosed-managed-xvf-reports-live-engine": {
        "runtime": _disclosed_runtime(primary_device="udp:9876", chip_enabled=True),
        "equals": {
            "audio_profile": {
                "state": "disclosed_stale", "active": "xvf_chip_aec",
                "reason": "output DAC has no codified chip-AEC calibration",
                "action": "Run sudo jasper-aec-commission",
            },
            "microphone": {"processing_mode": "Chip-AEC"},
        },
        "truthy": (("microphone", "wake_legs"),),
    },
    "disclosed-two-channel-xvf-reports-direct-mic": {
        "runtime": RuntimeAecEnv(
            primary_device="Array", chip_enabled=False,
            chip_aec_alignment=AlignmentHealth(
                "disclosed_stale",
                "echo cancellation unavailable until DFU flash to 6-channel firmware",
                "Re-flash the XVF to 6-channel firmware",
            ),
        ),
        "mic": MicProbe(xvf_present=True, capture_channels=2, recommended_channels=6),
        "bridge_active": False, "chip_available": False,
        "equals": {
            "audio_profile": {"state": "disclosed_stale", "active": "direct_mic"},
            "microphone": {"wake_legs": ["Direct mic"]},
        },
        "contains": {("audio_profile", "reason"): ("DFU flash",)},
    },
    "recommission-action-is-recommended": {
        "runtime": RuntimeAecEnv(
            primary_device="udp:9876", chip_enabled=True,
            chip_aec_alignment=AlignmentHealth(
                "disclosed_stale", "proof no longer describes this box",
                ACTION_RECOMMISSION,
            ),
        ),
        "equals": {"audio_profile": {"commission_recommended": True}},
    },
    "other-action-is-not-recommended": {
        "runtime": RuntimeAecEnv(
            primary_device="udp:9876", chip_enabled=True,
            chip_aec_alignment=AlignmentHealth(
                "disclosed_stale", "proof no longer describes this box",
                "Wait for jasper-outputd to restart, then run the reconciler",
            ),
        ),
        # The chip is bypassed while aec-init waits for outputd (ADR-0450).
        "equals": {
            "audio_profile": {"commission_recommended": False},
            "microphone": {"processing_mode": "Chip-AEC pending"},
        },
        "not_equals": {("audio_profile", "action"): ""},
    },
    "leftover-alignment-on-a-mic-less-box": {
        "runtime": _disclosed_runtime(),
        "mic": _NO_MIC, "bridge_active": False, "chip_available": False,
        # ADR-0450: no chip AEC is the direct mic, not a leftover verdict.
        "equals": {"audio_profile": {"state": "disabled", "active": "direct_mic"}},
    },
    "leftover-alignment-on-another-mic": {
        "runtime": _disclosed_runtime(primary_device="hw:CARD=Device"),
        "mic": MicProbe(xvf_present=False, capture_channels=2, recommended_channels=6),
        "bridge_active": False, "chip_available": False,
        "equals": {"audio_profile": {"state": "disabled"}},
    },
    "disclosed-managed-box-with-bridge-down": {
        "runtime": _disclosed_runtime(primary_device="udp:9876"),
        "bridge_active": False,
        "equals": {
            "audio_profile": {"state": "waiting_bridge", "active": None},
            "microphone": {"wake_legs": []},
        },
    },
}


@pytest.mark.parametrize("case", _STATUS_CASES.values(), ids=_STATUS_CASES)
def test_audio_profile_status_decision_table(case: dict) -> None:
    status = build_audio_profile_status(
        case.get("runtime", _READY_CHIP_RUNTIME),
        case.get("mic", _MANAGED_XVF),
        bridge_active=case.get("bridge_active", True),
        chip_available=case.get("chip_available", True),
    )

    if "exact_profile" in case:
        assert status["audio_profile"] == case["exact_profile"]
    for section, fields in case.get("equals", {}).items():
        for key, expected in fields.items():
            actual = status[section][key]
            if expected is None or isinstance(expected, bool):
                assert actual is expected
            else:
                assert actual == expected
    for (section, key), unexpected in case.get("not_equals", {}).items():
        assert status[section][key] != unexpected
    for (section, key), fragments in case.get("contains", {}).items():
        value = status[section][key]
        text = " ".join(value) if isinstance(value, list) else value
        for fragment in fragments:
            assert fragment in text
    for section, key in case.get("truthy", ()):
        assert status[section][key]


def _chip_box(
    *,
    aec_device: str,
    alignment_status: str,
    chip_available: bool = True,
) -> dict:
    return build_audio_profile_status(
        RuntimeAecEnv(
            primary_device="udp:9876",
            aec_device=aec_device,
            chip_enabled=True,
            chip_aec_alignment=AlignmentHealth(
                alignment_status, "chip-AEC alignment lost its proof",
                ACTION_RECOMMISSION if alignment_status == "disclosed_stale" else "",
            ),
        ),
        MicProbe(
            xvf_present=True,
            capture_channels=6,
            recommended_channels=6,
            alsa_card_name="XVF3800",
        ),
        bridge_active=True,
        chip_available=chip_available,
    )


@pytest.mark.parametrize(
    ("alignment_status", "aligned_state"),
    [("ready", "active"), ("disclosed_stale", "disclosed_stale")],
)
def test_a_mic_the_bridge_is_not_using_stops_every_arm_claiming_its_chip_beam(
    alignment_status, aligned_state,
):
    """One resolver answers which engine carries wake, so no arm can dissent:
    a configured AEC mic that is not the detected XVF card cannot be this
    chip's beam (issue #3073 item 2)."""
    aligned = _chip_box(aec_device="XVF3800", alignment_status=alignment_status)
    mismatched = _chip_box(aec_device="OtherCard", alignment_status=alignment_status)

    assert aligned["audio_profile"]["active"] == "xvf_chip_aec"
    assert aligned["audio_profile"]["state"] == aligned_state
    assert aligned["microphone"]["processing_mode"] == "Chip-AEC"

    assert mismatched["audio_profile"]["active"] is None
    assert mismatched["audio_profile"]["state"] == "pending"
    assert mismatched["microphone"]["processing_mode"] == "Chip-AEC pending"


def test_the_ready_arm_claims_no_chip_beam_it_was_never_allowed_to_arm():
    """Every live fact says chip, but the beam plan says this box may not arm
    chip-AEC, and `active` follows it."""
    status = _chip_box(
        aec_device="XVF3800",
        alignment_status="ready",
        chip_available=False,
    )

    assert status["audio_profile"]["active"] is None
    assert status["audio_profile"]["state"] == "unavailable"
    assert status["microphone"]["processing_mode"] == "Chip-AEC pending"
    assert status["microphone"]["wake_legs"] == []
