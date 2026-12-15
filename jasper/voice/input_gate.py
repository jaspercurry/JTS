# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Whether mic input may reach a turn, and the input held for the next one."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable

from jasper.audio_control.audio_buffer import AudioBuffer
from jasper.platform.log_event import log_event
from jasper.service_state.mic_mute_persistence import read_mic_muted, write_mic_muted

from .config import Config
from .turn_lifecycle import InputAdmissionClosed

logger = logging.getLogger(__name__)

# Wake fires at the end of "Hey Jarvis". Keep 7 × 80 ms of pre-roll so
# a fast speaker's command onset survives that detection delay.
PRE_ROLL_FRAMES = 7


class InputGate:
    """Mute, the measurement window, and the admission epoch.

    `WakeLoop` owns one and reads its fields on every frame; a manual start
    opens the same acquire window the wake path does.
    """

    def __init__(
        self,
        cfg: Config,
        measurement_active: asyncio.Event,
        *,
        sources: Iterable[str],
        initial_mic_muted: bool | None,
        on_invalidate: Callable[[], None],
        session_active: Callable[[], bool],
        end_turn: Callable[[str], Awaitable[object]],
        play_click: Callable[..., Awaitable[None]],
    ) -> None:
        self._cfg = cfg
        self.measurement_active = measurement_active
        self._sources = tuple(sources)
        self._on_invalidate = on_invalidate
        self._session_active = session_active
        self._end_turn = end_turn
        self._play_click = play_click

        # User-driven mic mute, set via the MUTE / UNMUTE UDS commands.
        # When True the wake loop drains frames from the mic queue but
        # skips wake detection and session forwarding, and any active
        # session ends at the moment of mute ("stop NOW" semantics).
        # Persisted to mic_mute_state_path so it survives daemon restarts
        # (deploy, watchdog, AEC reconciler, web-wizard saves): mute is a
        # privacy promise, and a silent un-mute on restart breaks it.
        self.mic_muted = (
            read_mic_muted(cfg.mic_mute_state_path)
            if initial_mic_muted is None else initial_mic_muted
        )
        if self.mic_muted:
            logger.info(
                "mic mute: restored from %s (mic is muted at startup)",
                cfg.mic_mute_state_path,
            )

        # The frozen prefix belongs to the accepted wake/manual start;
        # only later frames enter the acquire buffer.
        self.pre_roll: deque = deque(maxlen=PRE_ROLL_FRAMES)
        self.frozen_pre_roll: tuple | None = None
        self.acquiring: bool = False
        self.acquire_input_epoch = 0.0
        self.acquire_buffer = AudioBuffer()
        self.suspended: set[str] = set()
        self.admit_after = 0.0
        self._invalidation_reason = "MUTED"

    def invalidate(self, reason: str) -> None:
        self._on_invalidate()
        self.admit_after = time.monotonic()
        self._invalidation_reason = reason
        self.suspended.update(self._sources)
        self.pre_roll.clear()
        self.frozen_pre_roll = None
        self.acquire_buffer.clear()

    def check_admission(self, input_epoch: float) -> None:
        if self.mic_muted:
            raise InputAdmissionClosed("MUTED")
        if self.measurement_active.is_set():
            raise InputAdmissionClosed("MEASURING")
        if input_epoch != self.admit_after:
            raise InputAdmissionClosed(self._invalidation_reason)

    async def mute(self) -> str:
        """Pause input and end the active turn; repeated calls are no-ops."""
        if self.mic_muted:
            return "ok"
        self.mic_muted = True
        self.invalidate("MUTED")
        if self._session_active():
            try:
                await self._end_turn("mic_muted")
            except Exception as e:  # noqa: BLE001
                logger.warning("ending turn on mic mute: %s", e)
        write_mic_muted(self._cfg.mic_mute_state_path, True)
        log_event(logger, "mic.mute")
        await self._play_click(going_on=False)
        return "ok"

    async def unmute(self) -> str:
        """Resume listening. Idempotent."""
        if not self.mic_muted:
            return "ok"
        self.mic_muted = False
        self.invalidate("MUTED")
        write_mic_muted(self._cfg.mic_mute_state_path, False)
        log_event(logger, "mic.unmute")
        await self._play_click(going_on=True)
        return "ok"
