# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A CamillaDSP double that default-fills its readback the way the real DSP does.
"""

from __future__ import annotations

from typing import Any

import yaml

#: Keys CamillaDSP 4.1.3 adds at each level of a JTS-emitted config.
_TOP_LEVEL_DEFAULTS = {"title": None, "description": None, "processors": None}
_DEVICE_DEFAULTS = {
    "adjust_period": None,
    "capture_samplerate": None,
    "multithreaded": None,
    "rate_measure_interval": None,
    "resampler": None,
    "silence_threshold": None,
    "silence_timeout": None,
    "stop_on_rate_change": None,
    "volume_ramp_time": None,
    "worker_threads": None,
}
#: Capture-side only. Both endpoints in the capture are ``type: Alsa``, yet the
#: capture side gains these four and the playback side gains none — so the rule
#: is which side of the graph it is, NOT the device type. Applying them to both
#: over-fills by four keys, which the fixture pin catches.
_CAPTURE_DEFAULTS = {
    "labels": None,
    "link_mute_control": None,
    "link_volume_control": None,
    "stop_on_inactive": None,
}
_MIXER_MAPPING_DEFAULTS = {"mute": None}
_MIXER_SOURCE_DEFAULTS = {"mute": None, "scale": None}
_PIPELINE_STEP_DEFAULTS = {"description": None, "bypassed": None}
_FILTER_DEFAULTS = {"description": None}
#: Parameter defaults are per filter TYPE, not blanket — a ``Gain`` gains
#: ``scale`` and a ``Delay`` gains ``subsample``, while ``Limiter`` and
#: ``BiquadCombo`` gain neither. Filling them blindly would hand the graph
#: classifiers keys the real DSP never emits, which is its own kind of lie.
_FILTER_PARAMETER_DEFAULTS_BY_TYPE = {
    "Gain": {"scale": None},
    "Delay": {"subsample": None},
}


def _fill(target: Any, defaults: dict[str, Any]) -> None:
    if isinstance(target, dict):
        for key, value in defaults.items():
            target.setdefault(key, value)


def camilla_default_filled(text: str) -> str:
    """Return ``text`` as CamillaDSP itself would serialize it.
    """

    parsed = yaml.safe_load(text)
    if not isinstance(parsed, dict):
        return text
    _fill(parsed, _TOP_LEVEL_DEFAULTS)
    devices = parsed.get("devices")
    _fill(devices, _DEVICE_DEFAULTS)
    if isinstance(devices, dict):
        _fill(devices.get("capture"), _CAPTURE_DEFAULTS)
    mixers = parsed.get("mixers")
    if isinstance(mixers, dict):
        for mixer in mixers.values():
            mapping = mixer.get("mapping") if isinstance(mixer, dict) else None
            for entry in mapping if isinstance(mapping, list) else ():
                _fill(entry, _MIXER_MAPPING_DEFAULTS)
                sources = entry.get("sources") if isinstance(entry, dict) else None
                for source in sources if isinstance(sources, list) else ():
                    _fill(source, _MIXER_SOURCE_DEFAULTS)
    pipeline = parsed.get("pipeline")
    for step in pipeline if isinstance(pipeline, list) else ():
        _fill(step, _PIPELINE_STEP_DEFAULTS)
    filters = parsed.get("filters")
    if isinstance(filters, dict):
        for spec in filters.values():
            _fill(spec, _FILTER_DEFAULTS)
            if isinstance(spec, dict):
                _fill(
                    spec.get("parameters"),
                    _FILTER_PARAMETER_DEFAULTS_BY_TYPE.get(spec.get("type"), {}),
                )
    return yaml.safe_dump(parsed, sort_keys=True)


async def camilla_canonicalize(text: str) -> str:
    """Stand in for ``ReadConfig`` — the canonicalizer the boundary injects."""

    return camilla_default_filled(text)


def camilla_readback(text: str):
    """Build a ``GetConfig`` stand-in returning the default-filled ``text``."""

    async def _read() -> str:
        return camilla_default_filled(text)

    return _read
