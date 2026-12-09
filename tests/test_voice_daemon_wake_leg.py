# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The voice daemon's one wake leg ("on"): which device it is planned on,
and how a scored frame becomes at most one wake per user attempt."""
from __future__ import annotations

from collections import deque
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from jasper.voice.wake_detect import LegRuntime, configured_wake_legs
from tests._wake_loop import wake_loop_for_tests


def _cfg(mic_device="udp:9876", local_mic_present=None, manual_mic_sources=None):
    return SimpleNamespace(
        mic_device=mic_device,
        local_mic_present=local_mic_present,
        manual_mic_sources=manual_mic_sources or {},
    )


def _detector(score: float) -> MagicMock:
    d = MagicMock()
    d.threshold = 0.5
    d.score_frame = MagicMock(return_value=score)
    return d


def _wake_loop(device: str, score: float):
    [(spec, planned)] = configured_wake_legs(_cfg(mic_device=device))
    assert (spec.token, planned) == ("on", device)
    wl = wake_loop_for_tests(
        legs=[LegRuntime(spec, MagicMock(), _detector(score), deque(maxlen=8))],
    )

    async def _noop(**_kwargs):
        return None

    wl._arbitrate_acquire_drain = MagicMock(side_effect=_noop)
    return wl


def _frame() -> np.ndarray:
    return np.zeros(1280, dtype=np.int16)


@pytest.mark.parametrize(
    "device",
    [
        pytest.param("udp:9876", id="xvf_chip_beam"),
        pytest.param("Array", id="xvf_two_channel_direct"),
        pytest.param("hw:CARD=Device,DEV=0", id="other_usb_mic"),
    ],
)
async def test_a_wake_on_the_one_leg_opens_a_turn_for_every_mic_kind(device):
    wl = _wake_loop(device, score=0.85)
    assert wl.session_status()["last_wake_at"] is None

    await wl._handle_wake_frame(_frame())

    wl._arbitrate_acquire_drain.assert_called_once()
    assert wl._acquiring is True
    assert wl._wake_legs.refractory_until > 0
    wl._wake_legs.on.detector.reset.assert_called_once()
    assert isinstance(wl.session_status()["last_wake_at"], float)


async def test_a_wake_fire_records_the_on_leg_and_its_audio(monkeypatch):
    from jasper.voice import wake_telemetry

    class _Store:
        def __init__(self):
            self.begun: dict = {}
            self.attached: dict = {}

        async def begin_event(self, **kwargs):
            self.begun = kwargs
            return True

        async def attach_audio(self, **kwargs):
            self.attached = kwargs
            return True

    async def _no_wait(_sec):
        return None

    store = _Store()
    [(spec, _)] = configured_wake_legs(_cfg())
    ring: deque = deque(maxlen=8)
    wl = wake_loop_for_tests(
        legs=[LegRuntime(spec, MagicMock(), _detector(0.9), ring)],
        wake_event_store=store,
    )
    frame = np.full(1280, 1000, dtype=np.int16)
    ring.extend([frame, frame])

    fire = wl._wake_legs.score_frame(frame, capture_event=True)
    event_id = await wl._wake_telemetry.on_fire(**fire.wake_event)
    monkeypatch.setattr(wake_telemetry.asyncio, "sleep", _no_wait)
    await wl._wake_telemetry.finalize_event_audio(
        event_id, snapshot=wl._wake_legs.snapshot,
    )

    assert store.begun["fired_legs"] == "on"
    assert store.begun["trigger_kind"] == "fire_aec_on"
    assert store.begun["peak_score_aec_on"] == pytest.approx(0.9)
    assert isinstance(store.begun["mic_rms_dbfs_on"], float)
    assert store.attached["event_id"] == event_id
    assert store.attached["audio_on"] == frame.tobytes() * 2


async def test_subthreshold_frame_does_not_fire():
    wl = _wake_loop("udp:9876", score=0.07)

    await wl._handle_wake_frame(_frame())

    assert wl._wake_legs.refractory_until == 0.0
    wl._wake_legs.on.detector.reset.assert_not_called()
    wl._arbitrate_acquire_drain.assert_not_called()


async def test_refractory_blocks_immediate_re_fire():
    """The refractory early-out sits before scoring, so the second frame is
    not even scored."""
    wl = _wake_loop("udp:9876", score=0.9)

    await wl._handle_wake_frame(_frame())
    await wl._handle_wake_frame(_frame())

    assert wl._arbitrate_acquire_drain.call_count == 1
    assert wl._wake_legs.on.detector.score_frame.call_count == 1


# ---------------------------------------------------------------------------
# Push-to-talk-only speakers — no microphone of their own (today: a
# full-profile box whose mic is unplugged or never fitted, plus a WiiM
# Remote 2). Issue #2205: the start gate already lets these boxes run; these
# pin that the daemon then plans an input set it can actually open, and that
# a mic-BEARING speaker is never downgraded into the same shape by accident.
# ---------------------------------------------------------------------------


def test_no_local_mic_plus_accessory_plans_zero_wake_legs():
    """The published no-local-mic verdict + a published accessory source is
    the one shape that drops the wake leg.

    Without this the "on" leg is built against a card that is not there,
    run() re-raises InputDeviceUnavailable, and the daemon exits 66 before it
    ever reaches the manual-mic loop — the gate opens and the remote's button
    still does nothing.
    """
    legs = configured_wake_legs(_cfg(
        mic_device="Array",
        local_mic_present=False,
        manual_mic_sources={"wiim_remote_2": "udp:9892"},
    ))
    assert legs == []


def test_leg_planner_never_infers_push_to_talk_from_an_empty_mic_device():
    """An empty or odd `JASPER_MIC_DEVICE` must NOT be read as "this is a
    push-to-talk speaker".

    `Config.from_env` defaults `mic_device` to the literal "Array" and the AEC
    reconciler writes a real candidate name on its no-mic paths to clear a
    stale udp: device, so "empty device" is not evidence of anything on a
    real box. Only the reconciler's published verdict may drop the leg.
    """
    legs = configured_wake_legs(_cfg(
        mic_device="",
        manual_mic_sources={"wiim_remote_2": "udp:9892"},
    ))
    assert [(s.token, dev) for s, dev in legs] == [("on", "")]


def test_unresolved_local_mic_still_plans_the_wake_leg():
    """`unknown` (custom device, or no reconcile has run) is NOT `absent`.

    This is the property that keeps "this speaker has no room mic" separable
    from "the room mic should be here and isn't". Collapse them and a broken
    mic silently downgrades to push-to-talk on a box with no remote — a
    speaker that looks healthy and cannot hear.
    """
    legs = configured_wake_legs(_cfg(
        mic_device="UMIK-2",
        local_mic_present=None,
        manual_mic_sources={"wiim_remote_2": "udp:9892"},
    ))
    assert [(s.token, dev) for s, dev in legs] == [("on", "UMIK-2")]


def test_no_local_mic_without_an_accessory_still_plans_the_wake_leg():
    """No local mic AND no accessory is a BROKEN speaker, not a PTT one.

    The gate marker should have parked it before Python ran; if it somehow
    starts, the planned leg fails to open and the daemon parks loudly on
    exit 66 rather than idling deaf with no wake detection.
    """
    legs = configured_wake_legs(_cfg(mic_device="Array", local_mic_present=False))
    assert [(s.token, dev) for s, dev in legs] == [("on", "Array")]


def test_accessory_alongside_a_real_mic_keeps_the_wake_leg():
    """A push-to-talk remote on a speaker that DOES have a mic is additive:
    it adds a manual source without disabling wake detection."""
    legs = configured_wake_legs(_cfg(
        mic_device="udp:9876",
        local_mic_present=True,
        manual_mic_sources={"wiim_remote_2": "udp:9892"},
    ))
    assert [(s.token, dev) for s, dev in legs] == [("on", "udp:9876")]
