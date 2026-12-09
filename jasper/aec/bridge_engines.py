# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""AEC engines — the WebRTC AEC3 bindings and the selector in front of them.

Engine configuration arrives as an `overrides` mapping; every knob absent
from it falls back to the `JASPER_AEC_*` environment variable of the same
name, and then to the AEC3 lab pack's default (`jasper.audio_routes.aec_sweep`), so one
process can run the production engine off the environment and corpus lanes
off explicit overrides at the same time.
"""
from __future__ import annotations

import os
from typing import Protocol

from jasper.audio_routes.aec_sweep import (
    AGC1_ENABLED_ENV,
    AGC1_MAX_GAIN_DB_ENV,
    AGC1_TARGET_DBFS_ENV,
    NS_ENABLED_ENV,
    NS_LEVEL_ENV,
    knob_default,
)
from jasper.aec.bridge_telemetry import logger
from jasper.platform.env_load import parse_bool_value

# 320 samples @ 16 kHz = 20 ms, a multiple of WebRTC AEC3's 10 ms frame
# requirement (160 samples); the binding splits 320 → 2×160 internally per
# the AEC3 API contract.
FRAME_SAMPLES = 320
SAMPLE_RATE = 16000

# DTLN engine-selection env keys: not sweep knobs, so aec_sweep doesn't carry
# them, but read here and by wake_corpus/cli callers that report the same
# flags.
DTLN_ENABLED_ENV = "JASPER_AEC_DTLN_ENABLED"
CORPUS_USB_DTLN_ENABLED_ENV = "JASPER_AEC_CORPUS_USB_DTLN_ENABLED"


class Aec3Engine(Protocol):
    """The engine surface every caller relies on."""

    def process(self, mic: bytes, ref: bytes) -> bytes: ...

    def close(self) -> None: ...


class EngineSelector(Protocol):
    """`select_engine`, injected so caller modules stay one-way."""

    def __call__(
        self,
        overrides: dict[str, str] | None = None,
        label: str | None = None,
    ) -> Aec3Engine: ...


def _cfg_value(
    name: str,
    overrides: dict[str, str] | None = None,
    *,
    default: str | None = None,
) -> str:
    if overrides is not None and name in overrides:
        return overrides[name]
    return os.environ.get(
        name, knob_default(name) if default is None else default,
    )


def _cfg_bool(
    name: str,
    overrides: dict[str, str] | None = None,
    *,
    default: str | None = None,
) -> bool:
    return parse_bool_value(_cfg_value(name, overrides, default=default)) is True


class Aec3V1Engine:
    """WebRTC AEC3 via the jasper_aec3 v1.3-3 pybind11 binding.

    Splits each FRAME_SAMPLES (20 ms) buffer into 2× 10 ms windows, calls
    ProcessReverseStream + ProcessStream per window, and returns the joined
    AEC'd capture. Top-level AudioProcessing::Config knobs only — no deep
    EchoCanceller3Config access.
    """

    def __init__(
        self,
        overrides: dict[str, str] | None = None,
        label: str = "aec3_v1",
    ) -> None:
        from jasper_aec3 import Aec3

        ns_enabled = _cfg_bool(NS_ENABLED_ENV, overrides)
        ns_level = _cfg_value(NS_LEVEL_ENV, overrides).strip().lower()
        # AGC1 stays off by default; the lab pack's default is on.
        agc1_enabled = _cfg_bool(AGC1_ENABLED_ENV, overrides, default="0")
        agc1_target_dbfs = int(_cfg_value(AGC1_TARGET_DBFS_ENV, overrides))
        agc1_max_gain_db = int(_cfg_value(AGC1_MAX_GAIN_DB_ENV, overrides))
        enable_agc2 = _cfg_bool("JASPER_AEC_AGC2", overrides)
        stream_delay_ms = int(_cfg_value(
            "JASPER_AEC_STREAM_DELAY_MS", overrides,
        ))
        self._aec = Aec3(
            stream_delay_ms=stream_delay_ms,
            enable_agc2=enable_agc2,
            ns_enabled=ns_enabled,
            ns_level=ns_level,
            agc1_enabled=agc1_enabled,
            agc1_target_dbfs=agc1_target_dbfs,
            agc1_max_gain_db=agc1_max_gain_db,
        )
        logger.info(
            "engine=%s ns=%s/%s agc1=%s(target=%d,max=%ddB) "
            "agc2=%s stream_delay_ms=%d frame=%d rate=%d",
            label,
            "on" if ns_enabled else "off", ns_level,
            "on" if agc1_enabled else "off",
            agc1_target_dbfs, agc1_max_gain_db,
            "on" if enable_agc2 else "off", stream_delay_ms,
            FRAME_SAMPLES, SAMPLE_RATE,
        )

    def process(self, mic: bytes, ref: bytes) -> bytes:
        return self._aec.process(mic, ref)

    def close(self) -> None:
        # The pybind11 wrapper's std::unique_ptr<AudioProcessing> is freed
        # when the Python Aec3 instance is GC'd — no explicit teardown.
        pass


def select_engine(
    overrides: dict[str, str] | None = None,
    label: str | None = None,
) -> Aec3Engine:
    """Return the WebRTC AEC3 engine ready to `.process()`."""
    return Aec3V1Engine(overrides=overrides, label=label or "aec3_v1")
