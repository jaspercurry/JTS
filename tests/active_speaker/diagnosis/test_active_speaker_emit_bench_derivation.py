# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The offline render derivation's contract: swap the devices, touch nothing else."""

from __future__ import annotations

import math

import pytest
import yaml

from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset
from jasper.active_speaker.diagnosis.replay import derivation
from jasper.active_speaker.diagnosis.replay.derivation import (
    ArtifactHeader,
    EmitDerivationError,
    derive_offline_render_config,
)
from jasper.active_speaker.diagnosis.replay.render import DEPLOYED_PROCESSING_PRECISION
from jasper.bass_extension.dynamic import DynamicBassDescriptor
from jasper.bass_extension.dynamic_graph import apply_dynamic_bass_graph
from tests.active_speaker.declaration.test_active_speaker_profile import _two_way_preset

ACTIVE_PCM = "hw:CARD=DAC8x,DEV=0"
SHELF_Q = 1.0 / math.sqrt(2.0)
HEADER = ArtifactHeader(sample_rate_hz=48000, channels=2, bits_per_sample=16)


def _preset(layout: str = "mono") -> ActiveSpeakerPreset:
    return ActiveSpeakerPreset.from_mapping(_two_way_preset(layout))


def _emit(*, linearization=None, layout: str = "mono", **kwargs) -> str:
    return emit_active_speaker_baseline_config(
        _preset(layout),
        playback_device=ACTIVE_PCM,
        linearization=linearization,
        **kwargs,
    )


def _derive(text: str, *, header: ArtifactHeader = HEADER):
    return derive_offline_render_config(
        text,
        capture_filename="/tmp/stimulus.wav",
        capture_header=header,
        playback_filename="/tmp/out.raw",
        processing_precision=DEPLOYED_PROCESSING_PRECISION,
    )


def _lin() -> dict[str, list[dict[str, float | str]]]:
    return {
        "woofer": [{"biquad_type": "Peaking", "freq": 320.0, "q": 3.0, "gain": -4.0}],
        "tweeter": [
            {"biquad_type": "Highshelf", "freq": 8000.0, "q": SHELF_Q, "gain": -6.0}
        ],
    }


# --------------------------------------------------------------------------- #
# the graph is preserved verbatim
# --------------------------------------------------------------------------- #


def test_filters_mixers_and_pipeline_round_trip_verbatim() -> None:
    text = _emit(linearization=_lin())
    derived = yaml.safe_load(_derive(text).yaml_text)
    source = yaml.safe_load(text)
    assert derived["filters"] == source["filters"]
    assert derived["mixers"] == source["mixers"]
    assert derived["pipeline"] == source["pipeline"]


def test_whole_graph_render_keeps_native_bass_and_protection():
    source = yaml.safe_load(_emit())
    source = apply_dynamic_bass_graph(source, bass_channels=(0,), descriptor=DynamicBassDescriptor(
        linkwitz_transform={"source_hz": 60, "source_q": 0.707, "target_hz": 48, "target_q": 0.707},
        delta_highpass_hz=20, detector_lowpass_hz=120, compressor_threshold_dbfs=-30,
    ))
    derived = yaml.safe_load(_derive(yaml.safe_dump(source)).yaml_text)
    assert {k: v for k, v in derived.items() if k != 'devices'} == {k: v for k, v in source.items() if k != 'devices'}
    assert derived['devices']['capture']['type'] == 'WavFile'
    assert derived['devices']['playback']['type'] == 'File'
    assert derived['devices']['volume_limit'] == source['devices']['volume_limit'] == 0


def test_emitted_linearization_filters_appear_in_the_derived_config() -> None:
    """The filters under test survive derivation with their exact parameters."""

    derived = yaml.safe_load(_derive(_emit(linearization=_lin())).yaml_text)
    shelf = derived["filters"]["as_tweeter_linearization_shelf"]["parameters"]
    assert shelf["type"] == "Highshelf"
    assert shelf["freq"] == pytest.approx(8000.0)
    assert shelf["q"] == pytest.approx(SHELF_Q, abs=1e-6)
    assert shelf["gain"] == pytest.approx(-6.0)
    peak = derived["filters"]["as_woofer_linearization_peak_1"]["parameters"]
    assert (peak["type"], peak["freq"], peak["q"], peak["gain"]) == (
        "Peaking",
        320.0,
        3.0,
        -4.0,
    )


def test_graph_preservation_assert_fires_on_a_tampered_block() -> None:
    """The preservation gate is not a self-comparison that can never fail."""

    text = _emit(linearization=_lin())
    tampered = yaml.safe_load(text)
    tampered["filters"]["as_tweeter_linearization_shelf"]["parameters"]["q"] = 0.4759
    with pytest.raises(EmitDerivationError, match="filters block"):
        derivation._assert_graph_preserved(text, tampered)
    mixed = yaml.safe_load(text)
    mixed["mixers"]["split_active_2way"]["mapping"][0]["sources"][0]["gain"] = 0.0
    with pytest.raises(EmitDerivationError, match="mixers block"):
        derivation._assert_graph_preserved(text, mixed)


# --------------------------------------------------------------------------- #
# the device swap
# --------------------------------------------------------------------------- #


def test_devices_are_swapped_for_file_backed_ones() -> None:
    result = _derive(_emit())
    devices = yaml.safe_load(result.yaml_text)["devices"]
    assert devices["capture"] == {"type": "WavFile", "filename": "/tmp/stimulus.wav"}
    assert devices["playback"] == {
        "type": "File",
        "channels": 2,
        "filename": "/tmp/out.raw",
        "format": DEPLOYED_PROCESSING_PRECISION,
    }
    assert devices["enable_rate_adjust"] is False
    assert devices["samplerate"] == 48000
    assert result.sample_rate_hz == 48000
    assert result.playback_channels == 2


def test_capture_block_carries_no_channels_key() -> None:
    """``CaptureDeviceWavFile`` declares no ``channels`` and denies unknown fields."""

    result = _derive(_emit())
    assert "channels" not in yaml.safe_load(result.yaml_text)["devices"]["capture"]
    diff = result.receipt["device_diff"]
    assert diff["capture_channels_live_validated_only"] == 2
    assert diff["capture_type_live"] == "Alsa"
    assert diff["playback_device_key_live"] == ACTIVE_PCM


def test_live_rate_adjust_is_normalised_off() -> None:
    text = _emit()
    assert yaml.safe_load(text)["devices"]["enable_rate_adjust"] is True
    assert _derive(text).receipt["device_diff"]["enable_rate_adjust_live"] is True


@pytest.mark.parametrize(
    "header, message",
    [
        (ArtifactHeader(44100, 2, 16), "sample rate"),
        (ArtifactHeader(48000, 1, 16), "channel count"),
        (ArtifactHeader(48000, 2, 24), "16-bit"),
    ],
)
def test_stimulus_geometry_mismatch_refuses_before_any_render(header, message) -> None:
    with pytest.raises(EmitDerivationError, match=message):
        _derive(_emit(), header=header)


# --------------------------------------------------------------------------- #
# the admission gate
# --------------------------------------------------------------------------- #


def test_async_resampler_refuses() -> None:
    payload = yaml.safe_load(_emit())
    payload["devices"]["resampler"] = {"type": "AsyncSinc", "profile": "Balanced"}
    with pytest.raises(EmitDerivationError, match="Async"):
        _derive(yaml.safe_dump(payload, sort_keys=False))


def test_empty_or_unparseable_text_refuses() -> None:
    with pytest.raises(EmitDerivationError, match="empty"):
        _derive("   ")
    with pytest.raises(EmitDerivationError, match="not a mapping"):
        _derive("- a\n- b\n")


# --------------------------------------------------------------------------- #
# the program headroom the A/B has to account for
# --------------------------------------------------------------------------- #


def test_the_receipt_states_the_program_headroom_the_graph_carries() -> None:
    boosted = {"tweeter": [{"biquad_type": "Peaking", "freq": 12000.0, "q": 2.0, "gain": 14.0}]}
    flat, lifted = (_derive(text).receipt["headroom_gain_db"] for text in (_emit(), _emit(linearization=boosted)))
    assert lifted < flat == 0.0
