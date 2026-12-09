# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Policy-free WAV process mechanics.

Feature owners choose the ALSA lane, target, admission evidence, and repeat
policy.  This leaf emits the exact bytes an owner already admitted, and bounds
process diagnostics and cleanup without retaining a powerful audio or DSP host
object.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from jasper.platform.log_event import log_event

# Fixed, not __name__: operators grep the journal by this name.
logger = logging.getLogger("jasper.audio_measurement.playback")


class PlaybackFailureCode(str, Enum):
    """Closed failure vocabulary for a WAV emission attempt."""

    INVALID_REQUEST = "invalid_request"
    START_FAILED = "start_failed"
    TIMEOUT = "timeout"
    WAIT_FAILED = "wait_failed"
    PROCESS_FAILED = "process_failed"


class PlaybackCleanupState(str, Enum):
    """Observed cleanup state for an emitted child process."""

    NOT_NEEDED = "not_needed"
    KILLED_AND_REAPED = "killed_and_reaped"
    KILL_SENT_REAP_UNCONFIRMED = "kill_sent_reap_unconfirmed"


@dataclass(frozen=True)
class PlaybackObservation:
    """Process facts only; completed playback does not prove acoustic capture."""

    emission: Literal["unknown", "not_started", "possible", "completed"] = "unknown"
    failure_code: PlaybackFailureCode | None = None
    cleanup_state: PlaybackCleanupState | None = None
    returncode: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class WavPlaybackCancelled(asyncio.CancelledError):
    def __init__(self, observation: PlaybackObservation) -> None:
        super().__init__()
        self.observation = observation


@dataclass(frozen=True)
class PlaybackResult:
    """Successful, fully reaped WAV emission result."""

    wav_path: Path
    alsa_device: str
    returncode: int
    cleanup_state: PlaybackCleanupState = PlaybackCleanupState.NOT_NEEDED
    diagnostic_tail: str = ""


class PlaybackError(RuntimeError):
    """Typed WAV-process failure."""

    def __init__(
        self,
        message: str,
        *,
        code: PlaybackFailureCode,
        wav_path: Path,
        alsa_device: str,
        returncode: int | None = None,
        cleanup_state: PlaybackCleanupState = PlaybackCleanupState.NOT_NEEDED,
        diagnostic_tail: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.wav_path = wav_path
        self.alsa_device = alsa_device
        self.returncode = returncode
        self.cleanup_state = cleanup_state
        self.diagnostic_tail = diagnostic_tail

    @property
    def observation(self) -> PlaybackObservation:
        before_spawn = self.code in {
            PlaybackFailureCode.INVALID_REQUEST, PlaybackFailureCode.START_FAILED,
        }
        return PlaybackObservation(
            emission="not_started" if before_spawn else "possible",
            failure_code=self.code, cleanup_state=self.cleanup_state,
            returncode=self.returncode,
        )


class WavPlaybackCancelledBeforeSpawn(asyncio.CancelledError):
    """Cancelled while the admitted bytes were copied, before aplay could start."""


_DIAGNOSTIC_TAIL_BYTES = 8 * 1024
_PROCESS_CLEANUP_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class _CleanupOutcome:
    diagnostic_tail: str
    state: PlaybackCleanupState
    cancellation: asyncio.CancelledError | None = None


class _ProcessWaitFailure(RuntimeError):
    """Internal wrapper that keeps process/pipe failures catchable narrowly."""


async def _read_diagnostic_tail(stream: asyncio.StreamReader | None) -> str:
    if stream is None:
        return ""
    tail = bytearray()
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        tail.extend(chunk)
        if len(tail) > _DIAGNOSTIC_TAIL_BYTES:
            del tail[: len(tail) - _DIAGNOSTIC_TAIL_BYTES]
    return bytes(tail).decode(errors="replace").strip()


async def _wait_and_read_diagnostic_tail(
    proc: asyncio.subprocess.Process,
) -> str:
    stderr_task = asyncio.create_task(_read_diagnostic_tail(proc.stderr))
    try:
        await proc.wait()
        return await stderr_task
    except asyncio.CancelledError:
        stderr_task.cancel()
        stderr_task.add_done_callback(_consume_task_result)
        raise
    except Exception as exc:  # noqa: BLE001 -- process waits can fail arbitrarily
        stderr_task.cancel()
        stderr_task.add_done_callback(_consume_task_result)
        raise _ProcessWaitFailure from exc


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    try:
        task.exception()
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 -- cleanup cannot recover task failures
        pass


async def _settle_after_kill(
    task: asyncio.Task[str],
    *,
    cleanup_timeout_s: float,
) -> _CleanupOutcome:
    """Observe killed-process cleanup despite repeated caller cancellation."""

    waiter = asyncio.create_task(asyncio.wait({task}, timeout=cleanup_timeout_s))
    cancellation: asyncio.CancelledError | None = None
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError as exc:
            cancellation = exc
    waiter.result()
    if not task.done():
        task.cancel()
        task.add_done_callback(_consume_task_result)
        return _CleanupOutcome(
            diagnostic_tail="",
            state=PlaybackCleanupState.KILL_SENT_REAP_UNCONFIRMED,
            cancellation=cancellation,
        )
    try:
        diagnostic = task.result()
    except asyncio.CancelledError:
        return _CleanupOutcome(
            diagnostic_tail="",
            state=PlaybackCleanupState.KILL_SENT_REAP_UNCONFIRMED,
            cancellation=cancellation,
        )
    except _ProcessWaitFailure:
        return _CleanupOutcome(
            diagnostic_tail="",
            state=PlaybackCleanupState.KILL_SENT_REAP_UNCONFIRMED,
            cancellation=cancellation,
        )
    return _CleanupOutcome(
        diagnostic_tail=diagnostic,
        state=PlaybackCleanupState.KILLED_AND_REAPED,
        cancellation=cancellation,
    )


async def _kill_and_settle(
    proc: asyncio.subprocess.Process,
    task: asyncio.Task[str],
) -> _CleanupOutcome:
    try:
        if proc.returncode is None:
            proc.kill()
    except ProcessLookupError:
        pass
    except OSError:
        task.cancel()
        task.add_done_callback(_consume_task_result)
        return _CleanupOutcome(
            diagnostic_tail="",
            state=PlaybackCleanupState.KILL_SENT_REAP_UNCONFIRMED,
        )
    return await _settle_after_kill(
        task,
        cleanup_timeout_s=_PROCESS_CLEANUP_TIMEOUT_S,
    )


async def _drain_blocking_task(
    task: asyncio.Task[Any],
) -> tuple[Any, BaseException | None]:
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = exc
    return task.result(), cancellation


def validate_wav_playback_control(
    path: Path,
    *,
    alsa_device: str,
    timeout_s: float,
) -> float:
    _validate_alsa_device(alsa_device, wav_path=path)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise PlaybackError(
            "playback timeout must be a finite positive number",
            code=PlaybackFailureCode.INVALID_REQUEST,
            wav_path=path,
            alsa_device=alsa_device,
        )
    timeout = float(timeout_s)
    if not math.isfinite(timeout) or timeout <= 0:
        raise PlaybackError(
            "playback timeout must be a finite positive number",
            code=PlaybackFailureCode.INVALID_REQUEST,
            wav_path=path,
            alsa_device=alsa_device,
        )
    return timeout


def _validate_alsa_device(alsa_device: object, *, wav_path: Path) -> str:
    if not isinstance(alsa_device, str) or not alsa_device.strip():
        raise PlaybackError(
            "ALSA device must be a non-empty string",
            code=PlaybackFailureCode.INVALID_REQUEST,
            wav_path=wav_path,
            alsa_device=str(alsa_device),
        )
    return alsa_device


async def _play_wav_source(
    path: Path,
    *,
    spawn_path: str,
    pass_fds: tuple[int, ...],
    alsa_device: str,
    timeout_s: float,
) -> PlaybackResult:
    timeout = validate_wav_playback_control(
        path,
        alsa_device=alsa_device,
        timeout_s=timeout_s,
    )

    try:
        process_kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.DEVNULL,
            "stderr": asyncio.subprocess.PIPE,
            "pass_fds": pass_fds,
        }
        proc = await asyncio.create_subprocess_exec(
            "aplay",
            "-D",
            alsa_device,
            "-q",
            spawn_path,
            **process_kwargs,
        )
    except OSError as exc:
        log_event(
            logger,
            "audio_measurement.playback",
            operation="wav",
            result="failed",
            failure_code=PlaybackFailureCode.START_FAILED.value,
            device=alsa_device,
            level=logging.WARNING,
        )
        raise PlaybackError(
            f"could not start aplay: {exc}",
            code=PlaybackFailureCode.START_FAILED,
            wav_path=path,
            alsa_device=alsa_device,
        ) from exc

    operation_task = asyncio.create_task(_wait_and_read_diagnostic_tail(proc))
    try:
        diagnostic = await asyncio.wait_for(
            asyncio.shield(operation_task),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        cleanup = await _kill_and_settle(proc, operation_task)
        if cleanup.cancellation is not None:
            log_event(
                logger,
                "audio_measurement.playback",
                operation="wav",
                result="cancelled",
                device=alsa_device,
                cleanup_state=cleanup.state.value,
            )
            raise WavPlaybackCancelled(PlaybackObservation(
                emission="possible", cleanup_state=cleanup.state,
                returncode=proc.returncode,
            )) from cleanup.cancellation
        log_event(
            logger,
            "audio_measurement.playback",
            operation="wav",
            result="failed",
            failure_code=PlaybackFailureCode.TIMEOUT.value,
            device=alsa_device,
            cleanup_state=cleanup.state.value,
            level=logging.WARNING,
        )
        raise PlaybackError(
            f"aplay timed out after {timeout_s} s playing {path}",
            code=PlaybackFailureCode.TIMEOUT,
            wav_path=path,
            alsa_device=alsa_device,
            returncode=proc.returncode,
            cleanup_state=cleanup.state,
            diagnostic_tail=cleanup.diagnostic_tail,
        ) from exc
    except asyncio.CancelledError as exc:
        cleanup = await _kill_and_settle(proc, operation_task)
        log_event(
            logger,
            "audio_measurement.playback",
            operation="wav",
            result="cancelled",
            device=alsa_device,
            cleanup_state=cleanup.state.value,
        )
        raise WavPlaybackCancelled(PlaybackObservation(
            emission="possible", cleanup_state=cleanup.state,
            returncode=proc.returncode,
        )) from (cleanup.cancellation or exc)
    except _ProcessWaitFailure as exc:
        cleanup = await _kill_and_settle(proc, operation_task)
        if cleanup.cancellation is not None:
            log_event(
                logger,
                "audio_measurement.playback",
                operation="wav",
                result="cancelled",
                device=alsa_device,
                cleanup_state=cleanup.state.value,
            )
            raise WavPlaybackCancelled(PlaybackObservation(
                emission="possible", cleanup_state=cleanup.state,
                returncode=proc.returncode,
            )) from cleanup.cancellation
        log_event(
            logger,
            "audio_measurement.playback",
            operation="wav",
            result="failed",
            failure_code=PlaybackFailureCode.WAIT_FAILED.value,
            device=alsa_device,
            cleanup_state=cleanup.state.value,
            level=logging.WARNING,
        )
        raise PlaybackError(
            "aplay process wait failed",
            code=PlaybackFailureCode.WAIT_FAILED,
            wav_path=path,
            alsa_device=alsa_device,
            returncode=proc.returncode,
            cleanup_state=cleanup.state,
            diagnostic_tail=cleanup.diagnostic_tail,
        ) from (exc.__cause__ or exc)

    returncode = proc.returncode
    if returncode != 0:
        log_event(
            logger,
            "audio_measurement.playback",
            operation="wav",
            result="failed",
            failure_code=PlaybackFailureCode.PROCESS_FAILED.value,
            device=alsa_device,
            returncode=returncode,
            level=logging.WARNING,
        )
        raise PlaybackError(
            f"aplay failed (rc={returncode}, device={alsa_device}): {diagnostic}",
            code=PlaybackFailureCode.PROCESS_FAILED,
            wav_path=path,
            alsa_device=alsa_device,
            returncode=returncode,
            diagnostic_tail=diagnostic,
        )
    log_event(
        logger,
        "audio_measurement.playback",
        operation="wav",
        result="completed",
        device=alsa_device,
    )
    return PlaybackResult(
        wav_path=path,
        alsa_device=alsa_device,
        returncode=0,
        diagnostic_tail=diagnostic,
    )


def _anonymous_copy(wav: bytes) -> int:
    """A descriptor holding exactly ``wav``, with no name another writer can open.

    Linux: a memfd. Elsewhere (the macOS laptop tests): an unlinked temp file.
    """
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("jasper-measurement-wav")
    else:
        fd, name = tempfile.mkstemp(prefix="jasper-measurement-wav.")
        os.unlink(name)
    try:
        view = memoryview(wav)
        while view:
            view = view[os.write(fd, view):]
        os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd


async def play_wav_bytes(
    wav: bytes,
    *,
    wav_path: Path,
    alsa_device: str,
    timeout_s: float,
) -> PlaybackResult:
    """Emit exactly ``wav``, the bytes the owner admitted; ``wav_path`` only names it.

    aplay reads an anonymous copy through ``/proc/self/fd/N`` and ``pass_fds``,
    not a pipe: a stalled event loop must not under-run the sweep.
    """
    timeout = validate_wav_playback_control(
        wav_path,
        alsa_device=alsa_device,
        timeout_s=timeout_s,
    )
    copying = asyncio.create_task(asyncio.to_thread(_anonymous_copy, wav))
    fd, cancellation = await _drain_blocking_task(copying)
    if cancellation is not None:
        os.close(fd)
        raise WavPlaybackCancelledBeforeSpawn from cancellation
    try:
        return await _play_wav_source(
            wav_path,
            spawn_path=f"/proc/self/fd/{fd}",
            pass_fds=(fd,),
            alsa_device=alsa_device,
            timeout_s=timeout,
        )
    finally:
        os.close(fd)
