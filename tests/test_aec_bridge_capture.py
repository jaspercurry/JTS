# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pins for `jasper.aec.bridge_capture`.

The near-end capture thread owns what the bridge loop can never recover: the
stream geometry PortAudio actually negotiated.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jasper.aec import bridge_capture
from jasper.aec.bridge_capture import FRAME_SAMPLES, SAMPLE_RATE
from jasper.aec.bridge_telemetry import BridgeStats
from tests._aec_bridge_helpers import IDENTITY
from tests._sounddevice_stub import stub_sounddevice


def _input_stream(stream):
    class InputStream:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return stream

        def __exit__(self, *_args):
            return False

    return MagicMock(side_effect=InputStream)


def _stopped() -> threading.Event:
    event = threading.Event()
    event.set()
    return event


def test_mic_thread_logs_negotiated_input_latency(monkeypatch):
    stream = SimpleNamespace(
        latency=0.025,
        samplerate=15_990,
        blocksize=319,
    )
    input_stream = _input_stream(stream)
    stub_sounddevice(monkeypatch, SimpleNamespace(InputStream=input_stream))
    event = MagicMock()
    monkeypatch.setattr(bridge_capture, "log_event", event)
    stats = BridgeStats(IDENTITY)

    bridge_capture.mic_thread(
        MagicMock(),
        mic_device="test-mic",
        capture_latency="",
        stats=stats,
        shutdown=_stopped(),
    )

    input_stream.assert_called_once()
    assert input_stream.call_args.kwargs == {
        "device": "test-mic",
        "samplerate": SAMPLE_RATE,
        "channels": bridge_capture.MIC_CHANNELS,
        "dtype": "int16",
        "blocksize": FRAME_SAMPLES,
        "callback": input_stream.call_args.kwargs["callback"],
    }
    event.assert_called_once_with(
        bridge_capture.logger,
        "aec.mic_stream_latency",
        latency_s=0.025,
        requested_latency="default",
        samplerate=15_990,
        blocksize=319,
    )
    assert stats.snapshot()["capture_stream"] == {
        "sample_rate_hz": 15_990,
        "block_frames": 319,
        "input_latency_seconds": 0.025,
        "input_latency_frames": 400,
    }


@pytest.mark.parametrize(
    ("configured", "expected"),
    [("low", "low"), ("0.04", 0.04)],
)
def test_mic_thread_passes_configured_capture_latency(
    monkeypatch,
    configured,
    expected,
):
    stream = SimpleNamespace(
        latency=0.02,
        samplerate=SAMPLE_RATE,
        blocksize=FRAME_SAMPLES,
    )
    input_stream = _input_stream(stream)
    stub_sounddevice(monkeypatch, SimpleNamespace(InputStream=input_stream))

    bridge_capture.mic_thread(
        MagicMock(),
        mic_device="test-mic",
        capture_latency=configured,
        stats=BridgeStats(IDENTITY),
        shutdown=_stopped(),
    )

    assert input_stream.call_args.kwargs["latency"] == expected

