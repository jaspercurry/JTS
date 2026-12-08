# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract tests for the wake-leg registry (``jasper.playback_state.wake_legs``).

The registry is the single source of truth for leg identity + UDP
ports. These tests lock the wire / on-disk tokens and ports so the
historical ``wake_events`` rows keep their meaning.
"""
from __future__ import annotations

import pytest

from jasper.playback_state import wake_legs


# The frozen wire contract: token -> udp_port. These values are baked
# into the historical telemetry corpus, the fired_legs CSV, and every
# port jasper.cli.aec_bridge emits on. Changing one is a breaking change
# to on-disk data — this test exists to make that loud.
_EXPECTED_TOKEN_PORTS = {
    "on": 9876,
    "off": 9877,
    "dtln": 9878,
    "raw0": 9879,
    "ref": 9880,
    "usb_raw": 9881,
    "usb_webrtc": 9882,
    "usb_dtln": 9883,
    "chip_aec_150": 9887,
    "chip_aec_210": 9888,
    "xvf_raw0_webrtc_aec3": 9889,
    "xvf_raw0_dtln": 9890,
}


def test_registry_tokens_and_ports_match_frozen_contract():
    ports = {leg.token: leg.udp_port for leg in wake_legs.REGISTRY}
    assert ports == _EXPECTED_TOKEN_PORTS


def test_tokens_names_and_ports_are_unique():
    tokens = [leg.token for leg in wake_legs.REGISTRY]
    names = [leg.name for leg in wake_legs.REGISTRY]
    ports = [leg.udp_port for leg in wake_legs.REGISTRY]
    assert len(tokens) == len(set(tokens)), "duplicate leg token"
    assert len(names) == len(set(names)), "duplicate leg name"
    assert len(ports) == len(set(ports)), "duplicate udp port"


def test_wake_input_legs_in_priority_order():
    # WakeLoop OR-gates these; order is the daemon's leg priority. The
    # hardware-conditional chip-AEC beam legs follow the always-built
    # software legs (on/off/dtln) — the chip-AEC promotion moved them from
    # corpus-only into the wake-input set.
    assert [leg.token for leg in wake_legs.wake_input_legs()] == [
        "on", "off", "dtln", "chip_aec_150", "chip_aec_210",
    ]
    assert all(leg.wake_input for leg in wake_legs.wake_input_legs())


def test_chip_aec_beam_legs_are_wake_inputs():
    # The chip-AEC promotion: the XVF3800 fixed 150°/210° ASR beams are now
    # hardware-conditional wake inputs selected by the chip-AEC profile.
    # Their tokens + ports stay frozen so the historical corpus + analysis
    # tooling hold.
    for token, port in (("chip_aec_150", 9887), ("chip_aec_210", 9888)):
        leg = wake_legs.by_token(token)
        assert leg.wake_input is True
        assert leg.udp_port == port
        assert leg.kind is wake_legs.LegKind.HARDWARE_AEC


def test_corpus_legs_are_not_wake_inputs():
    for token in (
        "raw0", "ref", "usb_raw", "usb_webrtc", "usb_dtln",
        "xvf_raw0_webrtc_aec3", "xvf_raw0_dtln",
    ):
        assert wake_legs.by_token(token).wake_input is False


def test_by_token_round_trip():
    for leg in wake_legs.REGISTRY:
        assert wake_legs.by_token(leg.token) is leg


def test_lookup_raises_keyerror_on_miss():
    with pytest.raises(KeyError):
        wake_legs.by_token("nope")
