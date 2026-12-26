# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jasper.chip_aec.health import ACTION_WAIT_FOR_OUTPUTD, AlignmentHealth
from jasper.voice.config import Config
from jasper.voice.input_policy import (
    build_effective_speech_input_policy,
    contract_from_config,
    validate_openai_noise_reduction,
)


def _cfg(**overrides):
    values = {
        "voice_provider": "openai",
        "mic_device": "Array",
        "aec_chip_aec_enabled": False,
        "openai_noise_reduction": "auto",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_auto_disables_openai_noise_reduction_for_chip_aec_input():
    policy = build_effective_speech_input_policy(_cfg(
        mic_device="udp:9876",
        aec_chip_aec_enabled=True,
    ))

    assert policy.input_contract.profile == "xvf_chip_aec"
    assert policy.input_contract.beamformed is True
    assert policy.input_contract.already_processed is True
    assert policy.noise_reduction is None
    assert policy.noise_reduction_source == "auto_processed_input"
    assert policy.warnings == ()


@pytest.mark.parametrize("record,cancelling", [
    (AlignmentHealth("ready"), True),
    (AlignmentHealth("disclosed_stale", action=ACTION_WAIT_FOR_OUTPUTD), False),
])
@pytest.mark.parametrize("chip", [False, True])
@pytest.mark.parametrize("device,processed", [
    ("udp:9876", True),
    (" UDP:9876 ", True),
    ("udp://127.0.0.1:9876", True),
    ("udp://0.0.0.0:9876", True),
    ("udp://:9876", True),
    ("udp:9877", False),
    ("udp://192.0.2.10:9876", False),
    ("udp://localhost:9876", False),
    ("Array", False),
])
def test_only_the_bridge_address_is_processed_input(
    monkeypatch, record, cancelling, chip, device, processed,
):
    for key, value in record.to_env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("JASPER_VOICE_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("JASPER_MIC_DEVICE", device)
    monkeypatch.setenv("JASPER_AEC_CHIP_AEC_ENABLED", str(int(chip)))
    contract = contract_from_config(Config.from_env())
    # Only the chip-AEC carrier is processed input (ADR-0450).
    processed = processed and chip
    assert contract.echo_cancelled is (processed and cancelling)
    assert contract.beamformed is processed
    assert contract.source == device
    if not processed:
        assert contract.profile == ("direct_mic" if device == "Array" else "custom_udp")


@pytest.mark.parametrize(
    "mic_device, expected_provenance",
    [
        ("Array", "default"),  # known XVF3800 ALSA card name
        ("L16K6Ch", "default"),  # known flex-linear ALSA card name
        ("Some USB Mic", "operator"),  # not a known ALSA card name
        (None, "default"),  # not configured
    ],
)
def test_direct_mic_provenance_reflects_known_alsa_cards(
    mic_device, expected_provenance,
):
    contract = contract_from_config(_cfg(mic_device=mic_device))

    assert contract.profile == "direct_mic"
    assert contract.provenance == expected_provenance


def test_auto_asks_for_far_intent_on_raw_direct_mic_input():
    policy = build_effective_speech_input_policy(_cfg(mic_device="Array"))

    assert policy.input_contract.profile == "direct_mic"
    assert policy.input_contract.already_processed is False
    assert policy.noise_reduction == "far"
    assert policy.noise_reduction_source == "auto_raw_far"


def test_custom_udp_auto_leaves_provider_denoising_off_with_warning():
    policy = build_effective_speech_input_policy(_cfg(mic_device="udp:9999"))

    assert policy.input_contract.profile == "custom_udp"
    assert policy.noise_reduction is None
    assert policy.noise_reduction_source == "auto_unknown_udp"
    assert "Custom UDP input profile" in policy.warnings[0]


@pytest.mark.parametrize("knob, intent, warns", [
    ("near_field", "near", False),
    ("far_field", "far", True),
])
def test_explicit_knob_spelling_resolves_to_a_host_intent(knob, intent, warns):
    policy = build_effective_speech_input_policy(_cfg(
        mic_device="udp:9876",
        aec_chip_aec_enabled=True,
        openai_noise_reduction=knob,
    ))

    assert policy.noise_reduction == intent
    assert policy.noise_reduction_source == "explicit"
    assert bool(policy.warnings) is warns


def test_invalid_openai_noise_reduction_rejected():
    with pytest.raises(RuntimeError, match="JASPER_OPENAI_NOISE_REDUCTION"):
        validate_openai_noise_reduction("aggressive_magic")
