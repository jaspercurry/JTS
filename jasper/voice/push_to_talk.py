# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-voice's push-to-talk collaborator, which `WakeLoop` builds and calls;
nothing here reads loop state."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from jasper.accessories import status as accessory_status
from jasper.platform.log_event import log_event

from jasper.voice.mic_capture import MicCapture

logger = logging.getLogger(__name__)

# Time a push-to-talk turn leaves the model to start answering after the
# button closes the user's input.
#
# `idle_watchdog`'s pre-response timer is anchored at the turn's last PROGRESS
# event, and a quiet hold produces none (the OpenAI-shaped providers transcribe
# only after the commit). So the hold and the model's first-chunk latency share
# one `JASPER_IDLE_TIMEOUT_SEC` measured from turn open. That latency is
# 3-5 s, sometimes longer, for Live API providers.
PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC = 6.0

# Floor for the derived hold cap, so a very low JASPER_IDLE_TIMEOUT_SEC still
# gives a usable button. Below this the watchdog may win; `input_cap_sec` says
# so once.
PTT_MIN_INPUT_CAP_SEC = 5.0

# Must stay well under `Heartbeat`'s stale threshold
# (jasper/platform/watchdog.py) or the unit's WatchdogSec=30s would reap a
# healthy daemon; 2 s leaves 2.5x margin. Pinned by
# test_ptt_keepalive_stays_inside_heartbeat_stale_threshold.
#
# A tick proves the loop is iterating, not that the accessory still delivers
# audio: silence is a push-to-talk device's steady state, so frame flow cannot
# tell idle from dead. The adapter's link state can: see `PushToTalk.not_ready`.
PTT_KEEPALIVE_INTERVAL_SEC = 2.0

# Hard cap on user audio within a single turn, against stuck-on TVs and loud
# monologues. Generous, so verbose questions and dictation aren't clipped.
HARD_RECORDING_CAP_SEC = 30.0


class ManualMicRuntime:
    """One push-to-talk mic source, selected per turn by source id. Session
    audio only: no wake detector, no capture ring, no pre-roll from the room
    mic."""

    __slots__ = ("source_id", "mic")

    def __init__(self, source_id: str, mic: MicCapture):
        self.source_id = source_id
        self.mic = mic


async def keepalive_ticks() -> "AsyncIterator[None]":
    """Stands in for the primary mic's frame stream on a speaker with no
    always-listening mic.

    Ticks UNCONDITIONALLY, exactly like a mic's `frames()`: `run()` checks
    `_stop_event` on every item and ends a turn in flight before it returns.
    A stop check HERE would end the iteration first, and a SIGTERM mid-hold
    would leave the music ducked and the turn unfinished.
    """
    while True:
        yield None
        await asyncio.sleep(PTT_KEEPALIVE_INTERVAL_SEC)


class PushToTalk:
    def __init__(
        self, mics: list[ManualMicRuntime], *, have_wake_legs: bool,
    ) -> None:
        self.sources: dict[str, ManualMicRuntime] = {
            runtime.source_id: runtime for runtime in mics
        }
        self.active_source: str | None = None
        # Derived from what was actually opened, not from config:
        # `cfg.mic_device` defaults to the literal "Array", so an empty one
        # never occurs on a real box.
        self.only: bool = not have_wake_legs and bool(self.sources)
        self._cap_warned: bool = False

    def known(self, source_id: str) -> bool:
        """Also true for a remote that the accessory reconciler registered
        without arming (ADR-0372)."""
        return (
            source_id in self.sources
            or source_id in accessory_status.registered_mic_sources()
        )

    def not_ready(self, source_id: str) -> str | None:
        """Why ``source_id`` cannot stream right now, or None when it can.

        Read fresh from the adapter's own published facts on every call (issue
        #3346). A source this daemon did not open counts as not armed.
        """
        return accessory_status.mic_not_ready_reason(
            source_id, armed=source_id in self.sources,
        )

    def status(self) -> dict[str, dict[str, Any]]:
        """The sources this daemon opened count as armed, since only those can
        carry a hold."""
        return accessory_status.mic_readiness(self.sources)

    def input_cap_sec(self, idle_timeout_sec: float) -> float:
        """How long a held button may hold the user's input open.

        Not simply ``HARD_RECORDING_CAP_SEC``: a quiet hold makes no progress,
        so ``idle_watchdog`` would end the turn at ``JASPER_IDLE_TIMEOUT_SEC``
        (default 20 s) before a 30 s cap closes the input. The end of a turn
        cancels ``play_responses`` before it calls ``end_input``, so the user
        would get no answer at all rather than a truncated one. This cap leaves
        the model ``PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC``.

        The constant floor ``PTT_MIN_INPUT_CAP_SEC`` can defeat that when
        ``idle_timeout_sec`` is low. Two degraded bands result, each warned
        once per daemon:

        * ``cap < idle_timeout < cap + allowance``: a slow first chunk loses
          the answer. ``event=manual_mic.idle_timeout_too_low``.
        * ``idle_timeout <= cap``: the watchdog fires first, so every long hold
          loses its answer. ``event=manual_mic.hold_cap_unreachable``.

        The floor stands in both, because a usable button beats one that closes
        mid-sentence. The remedy is the operator's timeout, which both events
        name in ``needs_sec``.
        """
        headroom = idle_timeout_sec - PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC
        cap = min(HARD_RECORDING_CAP_SEC, max(PTT_MIN_INPUT_CAP_SEC, headroom))
        needs = cap + PTT_MODEL_FIRST_RESPONSE_ALLOWANCE_SEC
        # One latch: the bands exclude each other, and `idle_timeout_sec` is
        # fixed for the daemon's life.
        if not self._cap_warned:
            common: dict[str, Any] = {
                "cap_sec": f"{cap:.1f}",
                "idle_timeout_sec": f"{float(idle_timeout_sec):.1f}",
                "needs_sec": f"{needs:.1f}",
            }
            if cap >= idle_timeout_sec:
                self._cap_warned = True
                log_event(
                    logger,
                    "manual_mic.hold_cap_unreachable",
                    **common,
                    detail=(
                        "the idle watchdog reaps a held button BEFORE the "
                        "hold cap can close input, so every long hold ends "
                        "with no answer at all; raise "
                        "JASPER_IDLE_TIMEOUT_SEC to at least needs_sec"
                    ),
                    level=logging.WARNING,
                )
            elif needs > idle_timeout_sec:
                self._cap_warned = True
                log_event(
                    logger,
                    "manual_mic.idle_timeout_too_low",
                    **common,
                    detail=(
                        "raise JASPER_IDLE_TIMEOUT_SEC to at least "
                        "needs_sec; a long hold may end with no answer"
                    ),
                    level=logging.WARNING,
                )
        return cap

    def hold_cap_exceeded(
        self, elapsed: float, idle_timeout_sec: float,
    ) -> bool:
        """Whether this held button has exceeded the derived input cap.

        Local Silero deliberately does NOT run on a button turn:
        ``END_OF_UTTERANCE_SILENCE_SEC`` would close the input after 0.8 s of
        silence while the user still holds the button, and
        ``NO_SPEECH_ABORT_SEC`` would end the turn 5 s into a hold. The cap
        covers a button that is never released (wedged under a cushion, a
        release event the accessory never sends).

        It runs per frame, so if the frames stop instead (BLE drop mid-hold,
        adapter killed) the cap never runs: ``UdpMicCapture.frames`` is an
        untimed queue read. Then ``idle_watchdog`` reaps the turn, and the
        operator gets ``event=turn.silent_response reason=hold_timeout``.
        """
        cap = self.input_cap_sec(idle_timeout_sec)
        exceeded = elapsed >= cap
        if exceeded:
            # At most once per turn: closed input keeps later held-button
            # frames from reaching here.
            log_event(
                logger,
                "manual_mic.hold_cap",
                source=self.active_source or "primary",
                cap_sec=f"{cap:.1f}",
                idle_timeout_sec=f"{float(idle_timeout_sec):.1f}",
                level=logging.WARNING,
            )
        return exceeded
