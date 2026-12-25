# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Derive an offline render without changing the emitted speaker graph.

CamillaDSP v4.1.3's ``CaptureDeviceWavFile`` has no ``channels`` field;
capture geometry comes from the WAV header. ``PlaybackDevice::File`` requires
``channels``. See upstream ``src/config/mod.rs`` at tag v4.1.3.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import yaml

from jasper.active_speaker.program_headroom import written_headroom_db
from jasper.camilla.graph_yaml import load_graph_yaml


class EmitDerivationError(ValueError):
    """A derived render config could not be constructed, or failed its gate."""


@dataclass(frozen=True, slots=True)
class ArtifactHeader:
    sample_rate_hz: int
    channels: int
    bits_per_sample: int


@dataclass(frozen=True, slots=True)
class DerivedRenderConfig:
    """One emitted config made renderable offline, plus what it renders into."""

    yaml_text: str
    playback_channels: int
    sample_rate_hz: int
    receipt: dict[str, Any]


def _parse(text: str) -> dict[str, Any]:
    if type(text) is not str or not text.strip():
        raise EmitDerivationError("emitted config text is empty")
    try:
        parsed = load_graph_yaml(text)
    except yaml.YAMLError as exc:
        raise EmitDerivationError(f"emitted config text did not parse: {exc}") from exc
    if not isinstance(parsed, dict):
        raise EmitDerivationError("emitted config text is not a mapping")
    return parsed


def _positive_int(value: Any, what: str) -> int:
    if type(value) is not int or value <= 0:
        raise EmitDerivationError(f"{what} is not a positive integer")
    return value


def assert_no_async_resampler(devices: Mapping[str, Any]) -> None:
    resampler = devices.get("resampler")
    if isinstance(resampler, Mapping) and str(resampler.get("type", "")).startswith(
        "Async"
    ):
        raise EmitDerivationError(
            "live devices.resampler is an Async type, outside the offline render allowlist"
        )


def _assert_graph_preserved(source_text: str, derived: Mapping[str, Any]) -> None:
    """Everything but the devices is identical to the source.

    Re-parses the TEXT: the derived blocks are the parsed mapping's own objects,
    so comparing against that mapping could never fail.
    """

    reparsed = _parse(source_text)
    for key in ("filters", "mixers", "processors", "pipeline"):
        if reparsed.get(key) != derived.get(key):
            raise EmitDerivationError(
                f"derived {key} block differs from the emitted {key} block"
            )


def _derive_devices(
    live_devices: Mapping[str, Any],
    *,
    capture_filename: str,
    capture_header: ArtifactHeader,
    playback_filename: str,
    processing_precision: str,
) -> tuple[dict[str, Any], dict[str, Any], int, int]:
    """Swap the devices block; refuse before any render on a geometry mismatch.

    Returns ``(derived_devices, receipt_diff, sample_rate_hz, playback_channels)``.
    """

    live_capture = live_devices.get("capture")
    live_playback = live_devices.get("playback")
    if not isinstance(live_capture, Mapping):
        raise EmitDerivationError("emitted devices.capture is not a mapping")
    if not isinstance(live_playback, Mapping):
        raise EmitDerivationError("emitted devices.playback is not a mapping")

    sample_rate = _positive_int(live_devices.get("samplerate"), "devices.samplerate")
    capture_channels = _positive_int(
        live_capture.get("channels"), "devices.capture.channels"
    )
    playback_channels = _positive_int(
        live_playback.get("channels"), "devices.playback.channels"
    )

    if capture_header.sample_rate_hz != sample_rate:
        raise EmitDerivationError(
            f"stimulus sample rate ({capture_header.sample_rate_hz}) does not "
            f"match devices.samplerate ({sample_rate})"
        )
    if capture_header.channels != capture_channels:
        raise EmitDerivationError(
            f"stimulus channel count ({capture_header.channels}) does not match "
            f"devices.capture.channels ({capture_channels})"
        )
    if capture_header.bits_per_sample != 16:
        raise EmitDerivationError(
            "stimulus is not 16-bit PCM "
            f"(got {capture_header.bits_per_sample}-bit)"
        )

    derived_capture: dict[str, Any] = {
        "type": "WavFile",
        "filename": capture_filename,
    }
    if "labels" in live_capture:
        derived_capture["labels"] = live_capture["labels"]
    derived_playback: dict[str, Any] = {
        "type": "File",
        "channels": playback_channels,
        "filename": playback_filename,
        "format": processing_precision,
    }

    derived: dict[str, Any] = {}
    for key, value in live_devices.items():
        if key == "capture":
            derived[key] = derived_capture
        elif key == "playback":
            derived[key] = derived_playback
        elif key == "enable_rate_adjust":
            derived[key] = False
        else:
            derived[key] = value
    derived.setdefault("enable_rate_adjust", False)

    diff = {
        "capture_type_live": live_capture.get("type"),
        "capture_type_derived": "WavFile",
        "capture_device_key_live": live_capture.get("device"),
        "capture_format_key_live": live_capture.get("format"),
        "capture_channels_live_validated_only": capture_channels,
        "playback_type_live": live_playback.get("type"),
        "playback_type_derived": "File",
        "playback_device_key_live": live_playback.get("device"),
        "playback_format_live": live_playback.get("format"),
        "playback_format_derived": processing_precision,
        "playback_channels": playback_channels,
        "enable_rate_adjust_live": live_devices.get("enable_rate_adjust"),
        "enable_rate_adjust_derived": False,
    }
    return derived, diff, sample_rate, playback_channels


def derive_offline_render_config(
    emitted_text: str,
    *,
    capture_filename: str,
    capture_header: ArtifactHeader,
    playback_filename: str,
    processing_precision: str,
) -> DerivedRenderConfig:
    """Preserve the whole graph, dynamic processors included, while replacing its devices with files."""

    live = _parse(emitted_text)
    devices = live.get("devices")
    if not isinstance(devices, Mapping):
        raise EmitDerivationError("emitted config has no devices mapping")
    if not isinstance(live.get("pipeline"), list):
        raise EmitDerivationError("emitted config has no pipeline list")
    if not isinstance(live.get("filters"), Mapping):
        raise EmitDerivationError("emitted config has no filters mapping")

    assert_no_async_resampler(devices)

    derived_devices, device_diff, sample_rate, playback_channels = _derive_devices(
        devices,
        capture_filename=capture_filename,
        capture_header=capture_header,
        playback_filename=playback_filename,
        processing_precision=processing_precision,
    )

    derived: dict[str, Any] = {}
    for key, value in live.items():
        derived[key] = derived_devices if key == "devices" else value
    _assert_graph_preserved(emitted_text, derived)

    return DerivedRenderConfig(
        yaml_text=yaml.safe_dump(derived, sort_keys=False),
        playback_channels=playback_channels,
        sample_rate_hz=sample_rate,
        receipt={
            "device_diff": device_diff,
            "processing_precision": processing_precision,
            "sample_rate_hz": sample_rate,
            "headroom_gain_db": 0.0 - written_headroom_db(emitted_text),
        },
    )


__all__ = [
    "DerivedRenderConfig",
    "EmitDerivationError",
    "assert_no_async_resampler",
    "derive_offline_render_config",
]
