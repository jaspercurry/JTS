# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Lightweight CamillaDSP config contract shared by DSP config emitters.

Keep this module import-cheap: socket-activated web surfaces build and inspect
CamillaDSP YAML with it, and must not pull NumPy/SciPy into ``jasper-web``.

Vocabulary only. Resolution that reads hardware, the environment or the lab
override artifact lives in :mod:`jasper.camilla.latency`.
"""

from __future__ import annotations

import math
import textwrap
from pathlib import Path
from typing import Any, Mapping

from jasper.platform.biquad import RESPONSE_SAMPLE_RATE_HZ
from jasper.camilla.emit import DEFAULT_VOLUME_LIMIT_DB
from jasper.fanin.coupling import (
    RING_CAPTURE_DEVICE,
    RING_PCM_DEVICES,
    RING_PLAYBACK_DEVICE,
)


# Capture is Ring A and playback is Ring B, aliased so that they cannot drift
# from the rings' own device names. The rings are the only fan-in -> CamillaDSP
# -> outputd transport (ADR-0100): a config that names another playback lane
# takes music around jasper-outputd while TTS still goes through it.
DEFAULT_CAPTURE_DEVICE = RING_CAPTURE_DEVICE
DEFAULT_PLAYBACK_DEVICE = RING_PLAYBACK_DEVICE
ACTIVE_OUTPUTD_PLAYBACK_DEVICE = "outputd_active_content_playback"
DEFAULT_CAPTURE_FORMAT = "S32_LE"
# The bonded-leader pipe and the parked graph's /dev/null File sink. Pinned apart
# from :data:`~jasper.fanin.coupling.DEFAULT_PLAYBACK_FORMAT`: snapserver's pipe
# source is a fixed-format wire contract (`sampleformat=48000:16:2` in
# jasper.multiroom.reconcile_plan).
DEFAULT_PIPE_SINK_FORMAT = "S16_LE"
# The live pair-balance Gain of the active driver-domain graph.
DRIVER_DOMAIN_PAIR_TRIM_FILTER = "pair_balance_trim"


DEFAULT_SAMPLE_RATE = RESPONSE_SAMPLE_RATE_HZ
DEFAULT_CHUNKSIZE = 1024
DEFAULT_TARGET_LEVEL = 2048
#: CamillaDSP frames queued ahead of an ordinary (non-ring) ALSA sink. A
#: ring-ended graph takes ``jasper.fanin.coupling.RING_CAMILLA_QUEUELIMIT``.
DEFAULT_QUEUELIMIT = 4
#: camilla#1's websocket port with nothing overriding it.
DEFAULT_CAMILLA_PORT = 1234


def resolve_enable_rate_adjust(playback_device: str | None) -> bool:
    """Whether CamillaDSP's rate adjuster can steer THIS graph's sink.

    False for ``None``, the ``File`` sink, which has no output clock to follow.
    False for a ring PCM (:data:`~jasper.fanin.coupling.RING_PCM_DEVICES`): it
    is an ioplug, alsa-lib reports card -1 for every ioplug, so CamillaDSP
    builds no HCtl and has no mixer element to actuate; a requested ``true``
    would echo back on ``capture_status.rate_adjust`` while nothing moved. See
    ADR-0218.
    """

    return playback_device is not None and playback_device not in RING_PCM_DEVICES


def ensure_volume_limit_db(value: float) -> float:
    """Return a ``devices.volume_limit`` as a float, or raise ``ValueError``
    above the JTS safety ceiling.

    0 dB is the hard software ceiling (AGENTS.md non-negotiable 1): a graph
    must never let the main fader boost above full scale. The graph doors ask
    here, so the threshold has one home.
    """
    try:
        out = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError("volume_limit_db must be numeric") from e
    if not math.isfinite(out):
        raise ValueError("volume_limit_db must be finite")
    if out > DEFAULT_VOLUME_LIMIT_DB:
        raise ValueError("volume_limit_db must not exceed 0 dB")
    return out


class VolumeLimitViolation(ValueError):
    """A CamillaDSP graph write that breaks the JTS hearing ceiling.

    ``code`` is stable: ``volume_limit_missing``, ``volume_limit_positive``, or
    ``patch_touches_devices`` (a partial-config patch may write running-filter
    parameters, never the ``devices`` block the ceiling lives in).
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def check_volume_limit(text: str) -> None:
    """Raise :class:`VolumeLimitViolation` unless a CamillaDSP graph text
    carries ``devices.volume_limit`` at or below the 0 dB ceiling.

    A missing key is as unsafe as a positive one: CamillaDSP then defaults the
    main fader's maximum to +50 dB, and its own ``--check`` accepts both.
    Duplicate keys that make the limit unreadable count as missing. See
    ADR-0313.
    """

    limit = parse_camilla_devices_config(text).get("volume_limit")
    if limit is None:
        raise VolumeLimitViolation(
            "config omits devices.volume_limit; CamillaDSP would default "
            "the main fader ceiling above 0 dB",
            code="volume_limit_missing",
        )
    try:
        ensure_volume_limit_db(limit)
    except ValueError as e:
        raise VolumeLimitViolation(
            f"devices.volume_limit={limit:.1f} dB exceeds the 0 dB JTS "
            "safety ceiling",
            code="volume_limit_positive",
        ) from e


def check_volume_limit_file(path: str | Path) -> None:
    """:func:`check_volume_limit` for a graph file. A file that cannot be read
    or decoded has no proven limit and fails as missing (ADR-0452); the read
    error is the violation's ``__cause__``."""

    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise VolumeLimitViolation(
            f"cannot read {path} to prove devices.volume_limit",
            code="volume_limit_missing",
        ) from e
    check_volume_limit(text)


def _clean_yaml_scalar(value: str) -> str:
    value = value.split("#", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _yaml_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def parse_camilla_devices_config(text: str) -> dict[str, Any]:
    """Return the small ``devices:`` subset that JTS inspects.

    Generated configs have a stable, simple YAML shape, so this parser needs no
    PyYAML. Ambiguous duplicate ``devices`` or direct ``volume_limit`` keys
    omit the limit so safety callers fail closed. A field that the block does
    not declare, or an unparseable value, omits its key.

    One read returns every field of a lane, because fields read one at a time
    can come from different revisions of the file.
    """

    text = textwrap.dedent(text)
    top_level_devices = 0
    for raw_line in text.splitlines():
        if raw_line.startswith((" ", "\t")):
            continue
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        raw_key = stripped.split(":", 1)[0].strip()
        if (
            len(raw_key) >= 2
            and raw_key[0] == raw_key[-1]
            and raw_key[0] in {"'", '"'}
        ):
            raw_key = raw_key[1:-1]
        if raw_key == "devices":
            top_level_devices += 1
    if top_level_devices != 1:
        return {}

    result: dict[str, Any] = {}
    in_devices = False
    devices_indent = 0
    direct_indent: int | None = None
    nested: str | None = None
    nested_indent = 0
    volume_limit_count = 0

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = _yaml_indent(raw_line)

        if not in_devices:
            if stripped == "devices:":
                in_devices = True
                devices_indent = indent
            continue

        if indent <= devices_indent and raw_line.lstrip() == raw_line:
            break

        if indent <= devices_indent:
            break

        if direct_indent is None:
            direct_indent = indent
        is_direct = indent == direct_indent

        if nested is not None and indent <= nested_indent:
            nested = None

        if stripped.endswith(":"):
            key = stripped[:-1].strip()
            if is_direct and key in {"capture", "playback"}:
                nested = key
                nested_indent = indent
            continue

        if ":" not in stripped:
            continue
        key, raw_value = stripped.split(":", 1)
        key = key.strip()
        value = _clean_yaml_scalar(raw_value)

        if is_direct and key in {
            "samplerate",
            "chunksize",
            "target_level",
            "queuelimit",
        }:
            try:
                result[key] = int(value)
            except ValueError:
                continue
            continue

        if is_direct and key == "enable_rate_adjust":
            lowered = value.strip().lower()
            if lowered in {"true", "false"}:
                result[key] = lowered == "true"
            continue

        if is_direct and key == "volume_limit":
            volume_limit_count += 1
            if volume_limit_count > 1:
                result.pop("volume_limit", None)
                continue
            try:
                parsed_limit = float(value)
            except ValueError:
                continue
            if math.isfinite(parsed_limit):
                result[key] = parsed_limit
            continue

        if nested in {"capture", "playback"} and indent > nested_indent:
            if key == "device":
                result[f"{nested}_device"] = value
                continue
            if key in {"format", "type", "filename"}:
                if value:
                    result[f"{nested}_{key}"] = value
                continue
            if key == "channels":
                try:
                    result[f"{nested}_channels"] = int(value)
                except ValueError:
                    continue

    return result


def devices_playback_is_pipe(devices: Mapping[str, Any], fifo: str) -> bool:
    """True when a parsed ``devices`` subset's playback lane is a ``File``
    sink writing ``fifo``, the bonded-leader pipe. The FILENAME counts: any
    other ``File`` sink (the parked graph's ``/dev/null``) is not the bond.
    """

    return (
        devices.get("playback_type") == "File"
        and devices.get("playback_filename") == fifo
    )


def playback_is_pipe(text: str, fifo: str) -> bool:
    """:func:`devices_playback_is_pipe` for config text."""
    return devices_playback_is_pipe(parse_camilla_devices_config(text), fifo)


def read_camilla_devices_config(path: str | Path | None) -> dict[str, Any] | None:
    """Best-effort file reader for :func:`parse_camilla_devices_config`."""

    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    parsed = parse_camilla_devices_config(text)
    return parsed or None
