# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.active_speaker.graph.ring_wire import resolve_ring_wire
from jasper.camilla.config_contract import DEFAULT_CAPTURE_FORMAT, resolve_enable_rate_adjust
from jasper.camilla.emit import emit_devices_block
from jasper.camilla.latency import resolve_camilla_latency_for_devices
from jasper.fanin.coupling import (
    DEFAULT_PLAYBACK_FORMAT, RING_ACTIVE_PLAYBACK_DEVICE, RING_CAMILLA_GEOMETRY, RING_CAPTURE_DEVICE, RING_PCM_DEVICES,
)
from jasper.fanin.ring_header import MAX_RING_CHANNELS, MIN_RING_CHANNELS
from jasper.platform.json_fields import JsonFields

_JSON_FIELDS = JsonFields(ActiveSpeakerConfigError)

FORBIDDEN_ACTIVE_PLAYBACK_TOKENS = (
    "jasper_out",
    # The retired snd-aloop stereo lane: an old asound.conf can still resolve these on a box that has not reconciled.
    "outputd_content_playback",
    "outputd_content_capture",
    # The full-range STEREO ring: an active emitter pointed at it would put POST-crossover per-driver audio on a
    # full-range path. "jts_ring_playback" is not a substring of the ACTIVE ring, the legal target
    # (``jts_ring_active_playback``).
    "jts_ring_playback",
)


def _yaml_string(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActiveSpeakerConfigError(f"{field_name} is required")
    out = value.strip()
    if any(ch in out for ch in ('"', "\n", "\r")):
        raise ActiveSpeakerConfigError(f"{field_name} contains unsafe YAML characters")
    return out


def forbidden_playback_token(playback_device: str | None) -> str | None:
    """The FORBIDDEN_ACTIVE_PLAYBACK_TOKENS entry ``playback_device`` names, as a case-insensitive substring."""
    if not playback_device:
        return None
    lowered = playback_device.lower()
    for token in FORBIDDEN_ACTIVE_PLAYBACK_TOKENS:
        if token.lower() in lowered:
            return token
    return None


def _assert_ring_playback_width(playback_device: str, output_count: int) -> None:
    """Refuse a ring-targeted active emit whose width the ring cannot carry: the ioplug's attach compares the channel
    count against the on-disk header, so a width the transport cannot represent CRASHES the ring at attach
    (``RING_ATTACH_FATAL``).
    """
    if playback_device != RING_ACTIVE_PLAYBACK_DEVICE:
        return
    if not (MIN_RING_CHANNELS <= output_count <= MAX_RING_CHANNELS):
        raise ActiveSpeakerConfigError(
            f"active-ring playback requires {MIN_RING_CHANNELS}.."
            f"{MAX_RING_CHANNELS} channels, got {output_count}: the ring layout's "
            "accept-set cannot represent this width, and the ioplug attach "
            "compares the channel count field-by-field — emitting it would crash "
            "the ring rather than refuse it"
        )


def capture_device_for_playback(playback_device: str) -> str:
    """The capture device an active emit against ``playback_device`` must declare: the ring is the only transport
    (ADR-0100), so every playback device pairs with Ring A.
    """

    return RING_CAPTURE_DEVICE


@dataclass(frozen=True)
class ActiveEmitDevices:
    """The whole CamillaDSP ``devices:`` block an active emit against a sink needs, both halves in one object: a graph
    naming the ring on one side and the snd-aloop tap on the other goes silent. ``None`` latency fields are
    resolved at emit time.
    """

    capture_device: str
    capture_format: str
    playback_format: str
    chunksize: int | None
    target_level: int | None
    queuelimit: int | None
    enable_rate_adjust: bool

    def emit_kwargs(self) -> dict[str, Any]:
        return {field.name: getattr(self, field.name) for field in fields(self)}


def active_emit_devices(
    playback_device: str, *, topology: Any = None
) -> ActiveEmitDevices:
    """The device block an active emit against ``playback_device`` needs.

    For any of the three ring PCMs:

    - ``capture_device``: Ring A. Fan-in writes Ring A and does not feed the snd-aloop tap, so a graph that plays to
      the ring but captures ``plug:jasper_capture`` captures a device nobody writes: digital silence with every daemon
      healthy.
    - ``capture_format`` / ``playback_format``: ONE format for both, because the three rings share the fixed S32_LE
      program wire.
    - The latency knobs: :data:`~jasper.fanin.coupling.RING_CAMILLA_GEOMETRY` whole, the certified pairing, not the
      box floor an ordinary stereo graph carries (ADR-0218).
    """

    if playback_device not in RING_PCM_DEVICES:
        return ActiveEmitDevices(
            capture_device=capture_device_for_playback(playback_device),
            capture_format=DEFAULT_CAPTURE_FORMAT,
            playback_format=DEFAULT_PLAYBACK_FORMAT,
            chunksize=None,
            target_level=None,
            queuelimit=None,
            enable_rate_adjust=resolve_enable_rate_adjust(playback_device),
        )
    wire_format = resolve_ring_wire(topology).sample_format
    return ActiveEmitDevices(
        capture_device=capture_device_for_playback(playback_device),
        capture_format=wire_format,
        playback_format=wire_format,
        **RING_CAMILLA_GEOMETRY,
    )


def _finite_float(value: Any, field_name: str) -> float:
    return _JSON_FIELDS.finite_number(value, field_name)


def _positive_int(value: int, field_name: str) -> int:
    out = _JSON_FIELDS.integer(value, field_name)
    if out <= 0:
        raise ActiveSpeakerConfigError(f"{field_name} must be positive")
    return out


def _camilla_latency(
    capture_device: str,
    playback_device: str | None,
    chunksize: int | None,
    target_level: int | None,
    queuelimit: int | None,
) -> tuple[int, int, int]:
    chunksize, target_level, queuelimit = resolve_camilla_latency_for_devices(
        capture_device=capture_device,
        playback_device=playback_device,
        chunksize=chunksize,
        target_level=target_level,
        queuelimit=queuelimit,
    )
    return (
        _positive_int(chunksize, "chunksize"),
        _positive_int(target_level, "target_level"),
        _positive_int(queuelimit, "queuelimit"),
    )


def _playing_devices_block(
    *, playback_device: str, output_count: int, capture_channels: int = 2,
    capture_device: str, capture_format: str, playback_format: str, sample_rate: int,
    chunksize: int | None, target_level: int | None, queuelimit: int | None,
    enable_rate_adjust: bool | None,
) -> str:
    playback_device = _yaml_string(playback_device, "playback_device")
    forbidden_token = forbidden_playback_token(playback_device)
    if forbidden_token:
        raise ActiveSpeakerConfigError(
            "active-speaker graphs require an explicit active playback "
            f"device, not the existing {forbidden_token} lane"
        )
    _assert_ring_playback_width(playback_device, output_count)
    capture_device = _yaml_string(capture_device, "capture_device")
    chunksize, target_level, queuelimit = _camilla_latency(
        capture_device, playback_device, chunksize, target_level, queuelimit
    )
    if enable_rate_adjust is None:
        enable_rate_adjust = resolve_enable_rate_adjust(playback_device)
    return emit_devices_block(
        samplerate=_positive_int(sample_rate, "sample_rate"), chunksize=chunksize,
        queuelimit=queuelimit, target_level=target_level, enable_rate_adjust=enable_rate_adjust,
        capture_channels=capture_channels, capture_device=capture_device,
        capture_format=_yaml_string(capture_format, "capture_format"),
        playback_channels=output_count, playback_target=playback_device,
        playback_format=_yaml_string(playback_format, "playback_format"),
    )
