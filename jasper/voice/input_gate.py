# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Whether mic input may reach a turn, and the input held for the next one."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable

from jasper.audio_control.audio_buffer import AudioBuffer, InputFrame
from jasper.service_state.mic_mute_persistence import read_mic_muted, write_mic_muted

from .config import Config
from .turn_lifecycle import InputAdmissionClosed, TurnInput

logger = logging.getLogger(__name__)

# Wake fires at the end of "Hey Jarvis". Keep 7 × 80 ms of pre-roll so
# a fast speaker's command onset survives that detection delay.
PRE_ROLL_FRAMES = 7


class InputGate:
    """Mute, the admission epoch, the pre-roll and the acquire window.

    The only writer of this state: `WakeLoop` reads the properties and
    calls the methods. A wake and a manual start open the same window.
    """

    def __init__(
        self,
        cfg: Config,
        measurement_active: asyncio.Event,
        *,
        sources: Iterable[str],
        initial_mic_muted: bool | None,
        on_invalidate: Callable[[], None],
    ) -> None:
        self._cfg = cfg
        self._measurement_active = measurement_active
        self._sources = tuple(sources)
        self._on_invalidate = on_invalidate
        # User-driven mic mute, set via the MUTE / UNMUTE UDS commands.
        # When True the wake loop drains frames from the mic queue but
        # skips wake detection and session forwarding, and any active
        # session ends at the moment of mute ("stop NOW" semantics).
        # Persisted to mic_mute_state_path so it survives daemon restarts
        # (deploy, watchdog, AEC reconciler, web-wizard saves): mute is a
        # privacy promise, and a silent un-mute on restart breaks it.
        self._mic_muted = (
            read_mic_muted(cfg.mic_mute_state_path)
            if initial_mic_muted is None else initial_mic_muted
        )
        if self._mic_muted:
            logger.info(
                "mic mute: restored from %s (mic is muted at startup)",
                cfg.mic_mute_state_path,
            )
        # The frozen prefix belongs to the accepted wake/manual start;
        # only later frames enter the acquire buffer.
        self._pre_roll: deque = deque(maxlen=PRE_ROLL_FRAMES)
        self._frozen_pre_roll: tuple | None = None
        self._acquiring = False
        self._acquire_input_epoch = 0.0
        self._acquire_buffer = AudioBuffer()
        self._suspended: set[str] = set()
        self._admit_after = 0.0
        self._invalidation_reason = "MUTED"

    @property
    def mic_muted(self) -> bool:
        return self._mic_muted

    @property
    def admit_after(self) -> float:
        return self._admit_after

    @property
    def acquiring(self) -> bool:
        return self._acquiring

    @property
    def acquire_input_epoch(self) -> float:
        return self._acquire_input_epoch

    @property
    def acquire_dropped_frames(self) -> int:
        return self._acquire_buffer.dropped_frames

    @property
    def has_acquired_audio(self) -> bool:
        return bool(self._acquire_buffer)

    def turn_input(self, *, pre_roll: bool) -> TurnInput:
        return TurnInput(
            self._acquire_input_epoch if self._acquiring else self._admit_after,
            (
                tuple(self._pre_roll) if self._frozen_pre_roll is None
                else self._frozen_pre_roll
            ) if pre_roll else (),
        )

    def acquire_anchor(self) -> float:
        return self._admit_after if self._acquiring else 0.0

    def set_muted(self, muted: bool) -> None:
        self._mic_muted = muted
        self.invalidate("MUTED")

    def persist_mute(self, muted: bool) -> None:
        write_mic_muted(self._cfg.mic_mute_state_path, muted)

    def suspend(self, source: str) -> None:
        self._suspended.add(source)

    def resume(self, source: str) -> bool:
        """Whether `source` was suspended; it no longer is."""
        suspended = source in self._suspended
        self._suspended.discard(source)
        return suspended

    def hold(self, frame) -> None:
        self._pre_roll.append(frame)

    def clear_pre_roll(self) -> None:
        self._pre_roll.clear()

    def open_acquire(self, *, pre_roll: bool = True, readmit: bool = False) -> None:
        self._frozen_pre_roll = tuple(self._pre_roll) if pre_roll else ()
        if readmit:
            self._admit_after = time.monotonic()
        self._acquire_input_epoch = self._admit_after
        self._acquiring = True
        self._acquire_buffer.clear()

    def stop_acquiring(self) -> None:
        self._acquiring = False

    def close_acquire(self) -> None:
        self._acquiring = False
        self._acquire_buffer.clear()
        self._frozen_pre_roll = None

    def buffer(self, frame, captured_at: float, *, discontinuity: bool) -> None:
        self._acquire_buffer.append(frame, captured_at, discontinuity=discontinuity)

    def pop_acquired(self) -> InputFrame | None:
        return self._acquire_buffer.pop()

    def clear_acquired(self) -> None:
        self._acquire_buffer.clear()

    def invalidate(self, reason: str) -> None:
        self._on_invalidate()
        self._admit_after = time.monotonic()
        self._invalidation_reason = reason
        self._suspended.update(self._sources)
        self._pre_roll.clear()
        self._frozen_pre_roll = None
        self._acquire_buffer.clear()

    def check_admission(self, input_epoch: float) -> None:
        if self._mic_muted:
            raise InputAdmissionClosed("MUTED")
        if self._measurement_active.is_set():
            raise InputAdmissionClosed("MEASURING")
        if input_epoch != self._admit_after:
            raise InputAdmissionClosed(self._invalidation_reason)
