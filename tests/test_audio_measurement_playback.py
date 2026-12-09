# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jasper.audio_measurement.admission import playback
from tests._log_events import event_fields

from ._async_wait import wait_signalled


class _ExitedProcess:
    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()

    async def wait(self) -> int:
        return self.returncode


_WAV = b"RIFF" + bytes(range(256)) * 4


async def _play(
    tmp_path: Path,
    *,
    alsa_device: str = "test_pcm",
    timeout_s: float = 1.0,
    bound_s: float | None = None,
) -> playback.PlaybackResult:
    """Play fixed bytes through the player; ``bound_s`` time-boxes only the play."""
    play = playback.play_wav_bytes(
        _WAV, wav_path=tmp_path / "sweep.wav", alsa_device=alsa_device, timeout_s=timeout_s,
    )
    return await (play if bound_s is None else asyncio.wait_for(play, timeout=bound_s))


async def test_aplay_reads_an_anonymous_copy_of_the_bytes_through_an_inherited_fd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = []

    async def create(*args, **kwargs):
        calls.append((args, kwargs))
        inherited_fd, = kwargs["pass_fds"]
        assert os.pread(inherited_fd, len(_WAV) + 1, 0) == _WAV
        return _ExitedProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    caplog.set_level(logging.INFO, logger=playback.logger.name)
    result = await _play(tmp_path)

    (args, kwargs), = calls
    inherited_fd, = kwargs["pass_fds"]
    assert args == ("aplay", "-D", "test_pcm", "-q", f"/proc/self/fd/{inherited_fd}")
    assert kwargs["stdout"] is asyncio.subprocess.DEVNULL
    assert "stdin" not in kwargs
    assert not (tmp_path / "sweep.wav").exists()
    with pytest.raises(OSError):
        os.fstat(inherited_fd)
    assert result == playback.PlaybackResult(
        wav_path=tmp_path / "sweep.wav", alsa_device="test_pcm", returncode=0,
    )
    assert event_fields(caplog, "audio_measurement.playback")["result"] == "completed"


async def test_timeout_is_typed_and_reaped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Process:
        stderr = None

        def __init__(self) -> None:
            self.returncode = None
            self.killed = False
            self.terminated = asyncio.Event()

        async def wait(self):
            await self.terminated.wait()
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9
            self.terminated.set()

    process = Process()

    async def create(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)

    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path, timeout_s=0.001)

    assert caught.value.code is playback.PlaybackFailureCode.TIMEOUT
    assert caught.value.cleanup_state is (
        playback.PlaybackCleanupState.KILLED_AND_REAPED
    )
    assert process.killed is True


async def test_unconfirmed_cleanup_is_bounded_and_observable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Process:
        stderr = None
        returncode = None

        def __init__(self) -> None:
            self.never_exits = asyncio.Event()
            self.killed = False

        async def wait(self):
            await self.never_exits.wait()

        def kill(self):
            self.killed = True

    process = Process()

    async def create(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(playback, "_PROCESS_CLEANUP_TIMEOUT_S", 0.01)
    caplog.set_level(logging.WARNING, logger=playback.logger.name)

    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path, timeout_s=0.001, bound_s=0.2)

    assert caught.value.code is playback.PlaybackFailureCode.TIMEOUT
    assert caught.value.cleanup_state is (
        playback.PlaybackCleanupState.KILL_SENT_REAP_UNCONFIRMED
    )
    assert process.killed is True
    fields = event_fields(caplog, "audio_measurement.playback")
    assert fields["cleanup_state"] == "kill_sent_reap_unconfirmed"


async def test_process_wait_failure_is_not_suppressed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Process:
        stderr = None
        returncode = None

        async def wait(self):
            raise RuntimeError("wait backend broke")

        def kill(self):
            self.returncode = -9

    async def create(*_args, **_kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)

    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path)

    assert caught.value.code is playback.PlaybackFailureCode.WAIT_FAILED
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(caught.value.__cause__) == "wait backend broke"


async def test_nonzero_diagnostic_is_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def create(*_args, **kwargs):
        assert kwargs["stderr"] is asyncio.subprocess.PIPE
        return _ExitedProcess(returncode=7, stderr=b"x" * 20_000 + b"TAIL")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)

    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path)

    error = caught.value
    assert error.code is playback.PlaybackFailureCode.PROCESS_FAILED
    assert error.returncode == 7
    assert error.diagnostic_tail.endswith("TAIL")
    assert len(error.diagnostic_tail.encode()) <= playback._DIAGNOSTIC_TAIL_BYTES


async def test_startup_failure_is_typed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def create(*_args, **_kwargs):
        raise FileNotFoundError("aplay missing")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    caplog.set_level(logging.WARNING, logger=playback.logger.name)

    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path)

    assert caught.value.code is playback.PlaybackFailureCode.START_FAILED
    assert isinstance(caught.value.__cause__, FileNotFoundError)
    fields = event_fields(caplog, "audio_measurement.playback")
    assert fields["failure_code"] == "start_failed"


@pytest.mark.parametrize("alsa_device", ["", "  "])
async def test_empty_device_is_refused(
    tmp_path: Path,
    alsa_device: str,
) -> None:
    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path, alsa_device=alsa_device)
    assert caught.value.code is playback.PlaybackFailureCode.INVALID_REQUEST


@pytest.mark.parametrize("timeout_s", [0.0, -1.0, float("inf"), float("nan")])
async def test_invalid_timeout_is_refused(
    tmp_path: Path,
    timeout_s: float,
) -> None:
    with pytest.raises(playback.PlaybackError) as caught:
        await _play(tmp_path, timeout_s=timeout_s)
    assert caught.value.code is playback.PlaybackFailureCode.INVALID_REQUEST


def test_neutral_surface_requires_owner_policy() -> None:
    play_signature = inspect.signature(playback.play_wav_bytes)

    assert play_signature.parameters["alsa_device"].default is inspect.Parameter.empty
    assert not hasattr(playback, "DEFAULT_ALSA_DEVICE")


def test_shared_playback_holds_no_powerful_host_reference() -> None:
    # The import graph, in a fresh interpreter: this module must never be the
    # thing that drags the DSP controller into a measurement process.
    probe = (
        "import sys, jasper.audio_measurement.admission.playback;"
        "print('jasper.audio_control.camilla' in sys.modules)"
    )
    out = subprocess.check_output(
        [sys.executable, "-c", probe], text=True, stderr=subprocess.STDOUT
    )
    assert out.strip() == "False"


@pytest.mark.parametrize("reaped", [True, False])
async def test_wav_cancel_reports_observed_child_cleanup(tmp_path, monkeypatch, reaped):
    started, stopped = asyncio.Event(), asyncio.Event()

    class Process:
        stderr = None
        returncode = None

        async def wait(self):
            started.set()
            await stopped.wait()
            return self.returncode

        def kill(self):
            if reaped:
                self.returncode = -9
                stopped.set()

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(playback, "_PROCESS_CLEANUP_TIMEOUT_S", 0.01)
    task = asyncio.create_task(_play(tmp_path, alsa_device="null", timeout_s=10))
    await wait_signalled(started, "process wait() started", producer=task)
    task.cancel()
    with pytest.raises(playback.WavPlaybackCancelled) as error:
        await task
    assert error.value.observation.as_dict() == {
        "emission": "possible", "failure_code": None,
        "cleanup_state": "killed_and_reaped" if reaped else "kill_sent_reap_unconfirmed",
        "returncode": -9 if reaped else None,
    }
