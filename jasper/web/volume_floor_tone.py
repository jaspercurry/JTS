# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Held reference tone for the /sound/output/ volume-floor audition.

One coroutine holds the DSP writer lock that announces the tone to other
processes, a COMMISSIONING claim on the main fader, and the player. A tone
outlives its request, so the sound page's two routes reach the session through
``correction_runtime.run_async``. See ADR-0368.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from jasper.audio_measurement.stimulus.playback_lane import (
    CORRECTION_TONE_DIR,
    popen_correction_play,
)
from jasper.camilla import apply as dsp_apply
from jasper.platform.log_event import log_event
from jasper.sound.settings import SoundSettings, load_sound_settings
from jasper.volume.volume_carrier import write_main_mute
from jasper.volume.volume_curve import percent_to_db
from jasper.camilla.volume_owner import ClaimKind, VolumeClaimHandle, volume_owner

logger = logging.getLogger(__name__)

VOLUME_FLOOR_TONE_FREQS_HZ = (125.0, 500.0, 2000.0)
VOLUME_FLOOR_TONE_SOURCE_DBFS = -12.0
VOLUME_FLOOR_TONE_CHUNK_DURATION_S = 8.0
VOLUME_FLOOR_TONE_SEGMENT_DURATION_S = 0.75
VOLUME_FLOOR_TONE_MAX_DURATION_S = 10 * 60.0
VOLUME_FLOOR_TONE_SAMPLE_RATE = 48000
# A player that lives this long has opened the device, so the tone has started.
VOLUME_FLOOR_TONE_POLL_S = 0.08


def _volume_floor_tone_wav_path() -> Path:
    """Generate and cache the volume-floor reference WAV.

    A short repeating low/mid/high sequence, not a steady sine, so the floor is
    judged across the speaker rather than around one narrow frequency.
    """

    cache_dir = Path(
        os.environ.get("JASPER_VOLUME_FLOOR_TONE_DIR", str(CORRECTION_TONE_DIR))
    )
    freq_key = "-".join(str(int(freq)) for freq in VOLUME_FLOOR_TONE_FREQS_HZ)
    wav_path = cache_dir / (
        f"volume_floor_reference_{freq_key}Hz_"
        f"{int(VOLUME_FLOOR_TONE_CHUNK_DURATION_S * 1000)}ms_"
        f"{int(abs(VOLUME_FLOOR_TONE_SOURCE_DBFS) * 10)}dbm_"
        f"{VOLUME_FLOOR_TONE_SAMPLE_RATE}Hz_rounded.wav"
    )
    if wav_path.exists():
        return wav_path

    cache_dir.mkdir(parents=True, exist_ok=True)

    import numpy as np
    from scipy.io import wavfile

    sample_rate = VOLUME_FLOOR_TONE_SAMPLE_RATE
    total_n = int(round(VOLUME_FLOOR_TONE_CHUNK_DURATION_S * sample_rate))
    segment_n = max(1, int(round(VOLUME_FLOOR_TONE_SEGMENT_DURATION_S * sample_rate)))
    amp = 10 ** (VOLUME_FLOOR_TONE_SOURCE_DBFS / 20.0)
    fade = max(8, int(0.005 * sample_rate))
    parts: list[Any] = []
    samples_written = 0
    while samples_written < total_n:
        for freq_hz in VOLUME_FLOOR_TONE_FREQS_HZ:
            t = np.arange(segment_n, dtype=np.float64) / sample_rate
            sig = amp * np.sin(2 * math.pi * freq_hz * t)
            if fade * 2 < segment_n:
                sig[:fade] *= np.linspace(0.0, 1.0, fade) ** 2
                sig[-fade:] *= np.linspace(1.0, 0.0, fade) ** 2
            parts.append(sig)
            samples_written += len(sig)
            if samples_written >= total_n:
                break
    out = np.concatenate(parts)[:total_n]
    int16 = np.rint(np.clip(out, -1.0, 1.0) * 32767.0).astype(np.int16)
    tmp_path = wav_path.with_name(f".{wav_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        wavfile.write(str(tmp_path), sample_rate, int16)
        os.replace(tmp_path, wav_path)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
    logger.info(
        "volume floor reference tone cached: %s (%s Hz, %.1f s, %.1f dBFS)",
        wav_path,
        ",".join(str(int(freq)) for freq in VOLUME_FLOOR_TONE_FREQS_HZ),
        VOLUME_FLOOR_TONE_CHUNK_DURATION_S,
        VOLUME_FLOOR_TONE_SOURCE_DBFS,
    )
    return wav_path


def terminate_process(
    proc: subprocess.Popen[Any] | None,
    *,
    timeout: float = 0.75,
) -> None:
    """Best-effort bounded shutdown of a subprocess this page spawned.

    SIGTERM, then SIGKILL after ``timeout`` seconds, then give up: a page
    that cannot reap its own audible helper must still answer the request.
    """
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=timeout)
        except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
            pass
    except (OSError, ProcessLookupError):
        pass


@asynccontextmanager
async def _announced(
    idle_hold: Callable[[str], AbstractContextManager[Any]],
) -> AsyncIterator[None]:
    """Hold the DSP writer lock, or raise ``RuntimeError``: never play unannounced.
    The process that must restore the fader stays up as long."""
    config_dir = dsp_apply.CANONICAL_DSP_WRITER_LOCK_PATH.parent
    if not config_dir.is_dir():
        raise RuntimeError(f"CamillaDSP's config directory {config_dir} is missing")
    async with AsyncExitStack() as stack:
        stack.enter_context(idle_hold("volume floor tone"))
        try:
            await stack.enter_async_context(
                dsp_apply.dsp_writer_lock(source="volume_floor_tone")
            )
        except (OSError, ValueError) as exc:  # a lock timeout is an OSError
            raise RuntimeError(
                "another change to the speaker's sound is in progress; try the "
                "tone again when it finishes"
                if isinstance(exc, TimeoutError)
                else "the tone could not take the DSP writer lock"
            ) from exc
        yield


async def _unmute(camilla: Any, *, context: str) -> None:
    """Unmute for the tone; an unreachable CamillaDSP fails like any start step."""
    if not await write_main_mute(camilla, False, context=context):
        raise RuntimeError("CamillaDSP is unavailable")


async def _claim_floor_level(
    household_db: float, floor_target_db: float,
) -> VolumeClaimHandle | None:
    """Take the audition's COMMISSIONING claim over the household level.

    The household level is declared from the snapshot this audition just read:
    in the web process nothing else has told the owner what the speaker plays
    at, and without it the release below has no reference and would leave the
    fader parked at the floor.

    ``None`` when no owner is registered — the audition still runs, one level
    quieter than it asked for at worst. The owner logs that refusal itself.
    """
    owner = volume_owner()
    if owner is None:
        return None
    await owner.declare_household_level_db(household_db)
    return await owner.acquire_level(ClaimKind.COMMISSIONING, floor_target_db)


async def _release_floor_level(
    claim: VolumeClaimHandle | None, household_db: float,
) -> None:
    """Give the audition's claim back, landing on the household level.

    The declaration is outranked by the held claim and therefore writes
    nothing; the release is the single fader move.
    """
    owner = volume_owner()
    if owner is None or claim is None:
        return
    await owner.declare_household_level_db(household_db)
    await owner.release(claim)


async def _restore(
    camilla: Any, claim: VolumeClaimHandle | None, household_db: float, muted: bool,
) -> None:
    if muted:
        await write_main_mute(camilla, True, context="floor_tone_restore_mute")
        await _release_floor_level(claim, household_db)
    else:
        await _release_floor_level(claim, household_db)
        await write_main_mute(camilla, False, context="floor_tone_restore_unmute")


def _payload(*, floor_db: float, status: str, active: bool) -> dict[str, Any]:
    return {
        "ok": True,
        "active": active,
        "continuous": active,
        "status": status,
        "volume_floor_db": floor_db,
        "percent": 1,
        "db": round(percent_to_db(1, floor_db=floor_db), 3),
    }


def _playing(*, action: str, status: str, floor_db: float) -> dict[str, Any]:
    log_event(
        logger,
        "sound.volume_floor_tone",
        action=action,
        floor_db=f"{floor_db:.1f}",
        result="ok",
    )
    return _payload(floor_db=floor_db, status=status, active=True)


@dataclass
class _Audition:
    """One tone, from its start request until its restore is done."""

    floor_db: float
    # "ending" is final. Whatever ends the tone sets it, a stop included.
    state: Literal["starting", "playing", "ending"] = "starting"
    error: str = ""
    camilla: Any = None
    claim: VolumeClaimHandle | None = None
    task: asyncio.Task[None] = field(init=False)


class VolumeFloorToneSession:
    """At most one tone. Every call must run on one long-lived event loop."""

    def __init__(self) -> None:
        self._audition: _Audition | None = None
        # Stops so far: one must also reach a start that waits for the last restore.
        # See ADR-0368.
        self._stops = 0
        # Keeps the CamillaDSP writes of an update apart from those of the restore.
        self._camilla_op = asyncio.Lock()

    async def start_or_update(
        self, raw: dict[str, Any], *, camilla_factory: Callable[[], Any],
        idle_hold: Callable[[str], AbstractContextManager[Any]],
    ) -> dict[str, Any]:
        """Start or update a held tone at the proposed 1% volume floor.

        Non-persistent: only the /settings save path commits the chosen floor.
        """
        settings = SoundSettings.from_mapping(
            {
                **load_sound_settings().to_dict(),
                "volume_floor_db": raw.get("volume_floor_db"),
            }
        )
        floor_db = settings.volume_floor_db
        stops = self._stops
        while (audition := self._audition) is not None:
            if audition.state == "playing":
                return await self._update(audition, floor_db)
            await asyncio.sleep(VOLUME_FLOOR_TONE_POLL_S)
            if self._stops != stops:
                return _payload(floor_db=floor_db, status="stopped", active=False)

        audition = self._audition = _Audition(floor_db)
        task = audition.task = asyncio.create_task(
            self._hold(audition, camilla_factory, idle_hold),
        )
        try:
            while audition.state != "playing" and not task.done():
                await asyncio.sleep(VOLUME_FLOOR_TONE_POLL_S)
        except asyncio.CancelledError:
            audition.state = "ending"
            await asyncio.wait({task})
            raise
        if not task.done():
            return _playing(action="start", status="started", floor_db=floor_db)
        task.result()
        if audition.error:
            raise RuntimeError(audition.error)
        return _payload(floor_db=floor_db, status="stopped", active=False)

    async def _update(self, audition: _Audition, floor_db: float) -> dict[str, Any]:
        try:
            async with self._camilla_op:
                if audition.state == "playing":
                    # One settle, so the tone steps between floors instead of
                    # jumping to the household level and back down.
                    owner = volume_owner()
                    if owner is not None and audition.claim is not None:
                        audition.claim = await owner.relevel(
                            audition.claim, percent_to_db(1, floor_db=floor_db),
                        )
                    await _unmute(audition.camilla, context="floor_tone_update_unmute")
        except (
            asyncio.CancelledError, OSError, RuntimeError, ValueError, TypeError,
        ):
            # The route answers these 502, and the page shows that as stopped
            # and sends no stop: the tone stops here.
            await self.stop(reason="update_failed")
            raise
        if audition.state != "playing":
            return _payload(floor_db=floor_db, status="stale", active=False)
        audition.floor_db = floor_db
        return _playing(action="update", status="updated", floor_db=floor_db)

    async def stop(self, *, reason: str) -> dict[str, Any]:
        self._stops += 1
        audition = self._audition
        status = "idle" if audition is None else "stopped"
        payload = {"ok": True, "active": False, "status": status, "reason": reason}
        if audition is not None:
            playing = audition.state == "playing"
            audition.state = "ending"
            # Not after a start, which can wait 10 s for the writer lock.
            if playing:
                payload["volume_floor_db"] = audition.floor_db
                await asyncio.shield(audition.task)
        log_event(
            logger,
            "sound.volume_floor_tone",
            action="stop",
            reason=reason,
            status=status,
        )
        return payload

    async def _hold(
        self, audition: _Audition, camilla_factory: Callable[[], Any],
        idle_hold: Callable[[str], AbstractContextManager[Any]],
    ) -> None:
        """The tone's whole life. Nothing may cancel this task, which would cut the
        restore short: a stop sets the state.
        """
        try:
            # In a thread: a cold cache imports numpy/scipy and synthesizes the WAV.
            wav_path = await asyncio.to_thread(_volume_floor_tone_wav_path)
            async with _announced(idle_hold):
                if audition.state == "ending":
                    return
                camilla = audition.camilla = camilla_factory()
                original = await camilla.get_volume_and_mute(best_effort=True)
                if original is None:
                    raise RuntimeError("CamillaDSP volume state is unavailable")
                household_db, muted = original
                try:
                    audition.claim = await _claim_floor_level(
                        household_db, percent_to_db(1, floor_db=audition.floor_db),
                    )
                    await _unmute(camilla, context="floor_tone_start_unmute")
                    ended = await self._play(audition, wav_path)
                finally:
                    # Under the lock, so no reconciler sees the floor unannounced.
                    # A failed restore releases it too: a reconciler can repair
                    # the fader.
                    audition.state = "ending"
                    async with self._camilla_op:
                        await _restore(camilla, audition.claim, household_db, muted)
                if ended != "stopped":
                    log_event(
                        logger,
                        "sound.volume_floor_tone",
                        level=logging.WARNING,
                        action="restore",
                        reason=ended,
                        floor_db=f"{audition.floor_db:.1f}",
                    )
        finally:
            self._audition = None

    async def _play(self, audition: _Audition, wav_path: Path) -> str:
        """Loop the WAV until the tone ends; ``stopped``, ``timeout`` or ``error``."""
        deadline = time.monotonic() + VOLUME_FLOOR_TONE_MAX_DURATION_S
        while audition.state != "ending":
            try:
                proc = popen_correction_play(
                    wav_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                audition.error = str(exc)
                log_event(
                    logger,
                    "sound.volume_floor_tone",
                    level=logging.ERROR,
                    exc_info=True,
                    action="play",
                    result="error",
                )
                return "error"
            try:
                while True:
                    await asyncio.sleep(VOLUME_FLOOR_TONE_POLL_S)
                    if audition.state == "ending":
                        return "stopped"
                    if time.monotonic() >= deadline:
                        return "timeout"
                    if proc.poll() is not None:
                        break
                    audition.state = "playing"
            finally:
                terminate_process(proc)
            if proc.returncode != 0:
                audition.error = f"aplay exited with rc={proc.returncode}"
                log_event(
                    logger,
                    "sound.volume_floor_tone",
                    level=logging.WARNING,
                    action="play",
                    result="error",
                    rc=proc.returncode,
                )
                return "error"
        return "stopped"


VOLUME_FLOOR_TONE_SESSION = VolumeFloorToneSession()
