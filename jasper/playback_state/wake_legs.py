# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for wake-detection audio "legs".

A *leg* is one named audio stream the AEC bridge emits over UDP and a
consumer subscribes to by port. The voice daemon's wake loop
(``jasper.voice_daemon.WakeLoop``) OR-gates the legs with
``wake_input=True``; ``jasper.service_state.wake_ports`` and
``jasper.cli.aec_bridge`` (through ``jasper.aec.bridge_config.leg_default_port``)
read every port from here, so each wire port has exactly one definition.

Keep this file stdlib-only and import-cheap: the AEC bridge imports it.

Frozen-in-place contract: ``token`` is the on-the-wire / on-disk
identifier — the value in the ``wake_events.fired_legs`` CSV and the stem
of the ``wake_events`` per-leg columns — so a token is never renamed.
``name`` is the human / code-facing slug and is free to be more
descriptive.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class LegKind(str, Enum):
    """What kind of signal a leg carries. Descriptive metadata the
    topology key off (e.g. "always keep a RAW leg in the OR")."""

    SOFTWARE_AEC = "software_aec"  # the primary "on" leg
    NEURAL_AEC = "neural_aec"      # DTLN-aec
    CHIP_DSP = "chip_dsp"          # mic after the array chip's own BF/NS/AGC
    RAW = "raw"                    # unprocessed mic capture (no chip DSP)
    HARDWARE_AEC = "hardware_aec"  # a mic that cancels echo in hardware


@dataclass(frozen=True)
class LegSpec:
    """One named audio leg.

    name        human / code slug (e.g. "aec3"); free to be descriptive.
    token       FROZEN wire / on-disk key (e.g. "on"). Never rename: it is
                the fired_legs CSV value and the wake_events per-leg
                column stem.
    udp_port    localhost UDP port the bridge emits this leg on.
    kind        LegKind (descriptive).
    wake_input  True if WakeLoop OR-gates this leg for wake detection;
                False for raw0.
    """

    name: str
    token: str
    udp_port: int
    kind: LegKind
    wake_input: bool


# Ordered registry, production wake legs first (matching the daemon's
# "on" -> "off" -> "dtln" -> "chip_aec_150" -> "chip_aec_210" priority).
REGISTRY: tuple[LegSpec, ...] = (
    # --- production wake-detection legs (OR-gated by WakeLoop) ---
    # "on" carries the primary voice stream: the chip's primary beam.
    LegSpec("aec3", "on", 9876, LegKind.SOFTWARE_AEC, wake_input=True),
    # "off" and "dtln" have no producer: the bridge emits neither. WakeLoop
    # builds a leg only when its device var is non-empty, and the reconciler
    # leaves JASPER_MIC_DEVICE_RAW / _DTLN empty.
    LegSpec("chip_direct", "off", 9877, LegKind.CHIP_DSP, wake_input=True),
    LegSpec("dtln", "dtln", 9878, LegKind.NEURAL_AEC, wake_input=True),
    # Hardware-conditional extra chip-AEC beam legs — the XVF3800's fixed
    # 150°/210° ASR beams. WakeLoop only builds a chip leg when its device var
    # (cfg.mic_device_chip_aec_150/_210) is non-empty, which the AEC
    # reconciler sets from the matching per-beam custom toggle.
    LegSpec("chip_aec_150", "chip_aec_150", 9887, LegKind.HARDWARE_AEC, wake_input=True),
    LegSpec("chip_aec_210", "chip_aec_210", 9888, LegKind.HARDWARE_AEC, wake_input=True),
    # Truly-raw mic 0 (chip channel 2): the raw mic 0 ADC output with NO chip
    # DSP, not even MIC_GAIN. The bridge reads it for its near-end RMS and the
    # USB host-mic "raw" source; not a wake input.
    LegSpec("raw0", "raw0", 9879, LegKind.RAW, wake_input=False),
)


_BY_TOKEN = {leg.token: leg for leg in REGISTRY}


def by_token(token: str) -> LegSpec:
    """Look up a leg by its frozen wire / on-disk token. Raises ``KeyError``."""
    return _BY_TOKEN[token]


def wake_input_legs() -> tuple[LegSpec, ...]:
    """The production legs WakeLoop OR-gates, in priority order."""
    return tuple(leg for leg in REGISTRY if leg.wake_input)
