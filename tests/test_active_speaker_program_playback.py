# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Program playback orchestration.

Exercises play_program with a fake aplay boundary: the session volume assertion
and the fresh re-admission both gate playback, and the writer lock is held
across the play so no other DSP writer can replace the measurement graph
mid-capture.

The graph load/restore bracket this used to own moved to
``crossover_v2.session_graph.MeasurementSessionGraph`` (wave 6b) — its tests,
including the restore-failure pins, live in
``tests/test_crossover_v2_session_graph.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.active_speaker.program_admission import ProgramAdmission, ProgramAdmissionRefusal
from jasper.active_speaker.program_playback import (
    ProgramPlaybackError,
    ProgramPlaybackRefused,
    play_program,
)
from jasper.active_speaker.session_volume_plan import SessionVolumePlanError
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.admission.playback import PlaybackResult
from jasper.audio_measurement.program import RoleBand, build_measure_program


def _program():
    roles = [
        RoleBand("woofer", 0, FrequencyBand(500.0, 1600.0)),
        RoleBand("tweeter", 1, FrequencyBand(1600.0, 10_000.0)),
    ]
    return build_measure_program(
        {"woofer": -6.0, "tweeter": -6.0}, roles, downstream_gain_db=-65.0
    )


def _admission(program, *, allowed=True):
    return ProgramAdmission(
        stimulus_id=program.stimulus_id,
        phase=program.phase,
        session_volume_db=-65.0,
        segments=(),
        channels=(),
        refusals=() if allowed else (ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP,),
    )


class FakePlan:
    def __init__(self, *, ready=True):
        self._ready = ready
        self.measurement_volume_db = -65.0

    def assert_ready(self):
        if not self._ready:
            raise SessionVolumePlanError("not ready")


class Boundary:
    """Records the lock/playback sequence for one play_program run."""

    def __init__(self, *, play_ok=True):
        self.play_ok = play_ok
        self.order: list = []

    async def play_wav(self):
        self.order.append("play")
        if not self.play_ok:
            raise RuntimeError("aplay failed")
        return PlaybackResult(
            wav_path=Path("prog.wav"), alsa_device="correction_substream", returncode=0
        )

    @contextlib.asynccontextmanager
    async def writer_lock(self):
        self.order.append("lock")
        try:
            yield
        finally:
            self.order.append("unlock")


def _run(program, boundary, plan, *, admission=None):
    admission = admission if admission is not None else _admission(program)

    async def readmit():
        boundary.order.append("readmit")
        return admission

    return asyncio.run(
        play_program(
            program,
            session_volume_plan=plan,
            readmit=readmit,
            play_wav=boundary.play_wav,
            writer_lock=boundary.writer_lock,
        )
    )


def test_happy_path_readmits_then_plays_under_the_lock():
    program = _program()
    boundary = Boundary()
    result = _run(program, boundary, FakePlan())
    assert boundary.order == ["readmit", "lock", "play", "unlock"]
    assert result.playback.returncode == 0
    assert result.admission.allowed


def test_the_lock_is_released_when_playback_raises():
    """The writer lock is what keeps another DSP writer off the graph during a
    capture, so a failed play must still hand it back."""
    program = _program()
    boundary = Boundary(play_ok=False)
    with pytest.raises(RuntimeError, match="aplay failed"):
        _run(program, boundary, FakePlan())
    assert boundary.order[-1] == "unlock"


def test_refused_readmission_never_takes_the_lock():
    program = _program()
    boundary = Boundary()
    with pytest.raises(ProgramPlaybackRefused):
        _run(program, boundary, FakePlan(), admission=_admission(program, allowed=False))
    # No lock taken, nothing played.
    assert boundary.order == ["readmit"]


def test_session_volume_not_ready_blocks_before_readmit():
    program = _program()
    boundary = Boundary()
    with pytest.raises(SessionVolumePlanError):
        _run(program, boundary, FakePlan(ready=False))
    assert boundary.order == []  # assert_ready runs first, before readmit


_ADMITTED = b"RIFF admitted bytes"


class _ExitedAplay:
    returncode = 0
    stderr = None

    async def wait(self):
        return 0


class _LiveGraph:
    async def normalize_config_raw(self, text, **_kwargs):
        return text

    async def get_active_config_raw(self, **_kwargs):
        return "program: graph\n"


def _production_seams(tmp_path, monkeypatch, program, readmit):
    """The real play seams over a WAV of ``_ADMITTED`` identified as rendered.

    Returns the seams, the WAV path and the bytes each fake aplay spawn read.
    """
    from jasper.active_speaker import program_admission
    from jasper.active_speaker.crossover_v2.composition import bind_program_playback_seams
    from jasper.dsp_control import dsp_apply

    wav_path = tmp_path / "program.wav"
    wav_path.write_bytes(_ADMITTED)
    played: list[bytes] = []

    async def aplay(*argv, pass_fds, **_kwargs):
        fd = int(argv[-1].removeprefix("/proc/self/fd/"))
        assert fd in pass_fds
        played.append(os.pread(fd, 1 << 16, 0))
        return _ExitedAplay()

    monkeypatch.setattr(program_admission, "readmit_program_from_wav", readmit)
    monkeypatch.setattr(dsp_apply, "dsp_writer_lock", lambda *a, **kw: contextlib.nullcontext())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", aplay)
    seams = bind_program_playback_seams(
        _LiveGraph(), artifact=SimpleNamespace(sha256=hashlib.sha256(_ADMITTED).hexdigest()),
        config_dir=str(tmp_path), program=program, wav_path=str(wav_path), topology=object(),
        safety_profile={}, role_targets={}, session_volume_db=-65.0, graph_yaml="program: graph\n",
    )
    return seams, wav_path, played


def test_aplay_plays_the_exact_bytes_the_admission_evaluated(tmp_path, monkeypatch):
    """The bytes checked are the bytes played: a WAV replaced on disk after
    admission does not reach aplay."""
    program = _program()
    evaluated: list[bytes] = []

    def readmit(_program, wav, **_kwargs):
        evaluated.append(wav.read())
        (tmp_path / "program.wav").write_bytes(b"RIFF louder bytes written after admission")
        return _admission(program)

    seams, _wav_path, played = _production_seams(tmp_path, monkeypatch, program, readmit)

    asyncio.run(play_program(program, session_volume_plan=FakePlan(), **seams))

    assert played == evaluated == [_ADMITTED]


def test_a_wav_replaced_after_its_identity_was_recorded_refuses_before_any_audio(tmp_path, monkeypatch):
    """Provenance records the rendered identity as the stimulus played, so bytes
    that no longer match it are neither admitted nor played."""
    program = _program()
    evaluated: list[bytes] = []

    def readmit(_program, wav, **_kwargs):
        evaluated.append(wav.read())
        return _admission(program)

    seams, wav_path, played = _production_seams(tmp_path, monkeypatch, program, readmit)
    wav_path.write_bytes(b"RIFF louder bytes written after identification")

    with pytest.raises(ProgramPlaybackError):
        asyncio.run(play_program(program, session_volume_plan=FakePlan(), **seams))

    assert evaluated == played == []


@pytest.mark.parametrize("later", ["refused", "read_error"])
def test_a_later_failed_readmission_leaves_no_admitted_bytes_to_play(tmp_path, monkeypatch, later):
    """Bytes an earlier admission allowed are not played after a later one fails."""
    program = _program()
    verdicts = iter([True, False])

    def readmit(_program, _wav, **_kwargs):
        return _admission(program, allowed=next(verdicts))

    seams, wav_path, played = _production_seams(tmp_path, monkeypatch, program, readmit)

    async def run():
        assert (await seams["readmit"]()).allowed
        if later == "refused":
            assert not (await seams["readmit"]()).allowed
        else:
            wav_path.unlink()
            with pytest.raises(OSError):
                await seams["readmit"]()
        with pytest.raises(ProgramPlaybackError):
            await seams["play_wav"]()

    asyncio.run(run())
    assert played == []
