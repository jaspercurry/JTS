# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest

from jasper.platform.atomic_io import flock_held
from jasper.platform.systemd import no_hold
from jasper.volume.volume_carrier import CamillaCarrier
from jasper.camilla import apply as dsp_apply
from jasper.camilla.volume_owner import install_volume_owner
from jasper.web import volume_floor_tone

from tests._async_wait import wait_until
from tests._log_events import event_field_maps
from tests.volume_coordinator_fixtures import _FakeCamilla

HOUSEHOLD_DB = -18.0


class FakePlayer:
    """The `aplay` child: it plays until it is terminated, or exits with ``exits``."""

    started: list["FakePlayer"] = []
    exits: int | None = None

    def __init__(self, _wav_path, **_streams) -> None:
        self.returncode = self.exits
        FakePlayer.started.append(self)

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode

    @classmethod
    def install(cls, monkeypatch) -> None:
        monkeypatch.setattr(cls, "started", [])
        monkeypatch.setattr(volume_floor_tone, "popen_correction_play", cls)


@pytest.fixture
def audition(tmp_path, monkeypatch):
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("JASPER_VOLUME_FLOOR_TONE_DIR", str(tmp_path / "tones"))
    camilla = _FakeCamilla(db=HOUSEHOLD_DB)
    carrier = CamillaCarrier(camilla=camilla)
    install_volume_owner(carrier.volume_owner)
    FakePlayer.install(monkeypatch)
    return volume_floor_tone.VolumeFloorToneSession(), camilla, carrier.volume_owner


async def _start(session, camilla, idle_hold=no_hold) -> dict:
    return await session.start_or_update(
        {"volume_floor_db": -40.0}, camilla_factory=lambda: camilla, idle_hold=idle_hold,
    )


async def test_a_tone_holds_the_idle_exit_until_the_fader_is_back(audition):
    """A tone may play as long as the idle limit of jasper-web after its last request."""
    session, camilla, _owner = audition
    fader_at_release = []

    @contextlib.contextmanager
    def idle_hold(_label):
        yield
        fader_at_release.append(camilla._db)

    await _start(session, camilla, idle_hold)
    assert fader_at_release == []
    await session.stop(reason="stop")
    assert fader_at_release == [pytest.approx(HOUSEHOLD_DB)]


@pytest.mark.parametrize(
    ("muted", "context"),
    [(True, "floor_tone_restore_mute"), (False, "floor_tone_restore_unmute")],
)
async def test_a_restore_whose_mute_write_fails_still_releases_the_claim(
    audition, caplog, muted: bool, context: str,
):
    session, camilla, owner = audition
    caplog.set_level(logging.WARNING, logger="jasper")
    camilla.muted = muted
    await _start(session, camilla)
    assert owner.declared_level_db() < HOUSEHOLD_DB

    camilla.mute_accepted = False
    await session.stop(reason="stop")

    assert owner.declared_level_db() == pytest.approx(HOUSEHOLD_DB)
    assert await camilla.get_volume_db() == pytest.approx(HOUSEHOLD_DB)
    assert event_field_maps(caplog, "volume.main_mute") == [
        {"muted": str(muted).lower(), "context": context, "result": "failed"},
    ]


async def test_a_start_whose_unmute_fails_fails_the_start(audition, caplog):
    session, camilla, _owner = audition
    caplog.set_level(logging.WARNING, logger="jasper")
    camilla.mute_accepted = False

    with pytest.raises(RuntimeError):
        await _start(session, camilla)

    context = "floor_tone_start_unmute"
    assert event_field_maps(caplog, "volume.main_mute", context=context) == [
        {"muted": "false", "context": context, "result": "failed"},
    ]


async def test_a_stop_reaches_a_start_that_waits_for_the_last_restore(audition):
    session, camilla, _owner = audition
    await _start(session, camilla)
    first_stop = asyncio.create_task(session.stop(reason="stop"))
    waiting = asyncio.create_task(_start(session, camilla))
    await asyncio.sleep(0)

    await session.stop(reason="pagehide")

    assert (await asyncio.wait_for(waiting, timeout=5.0))["status"] == "stopped"
    assert (await first_stop)["status"] == "stopped"
    assert len(FakePlayer.started) == 1
    assert await camilla.get_volume_db() == pytest.approx(HOUSEHOLD_DB)


async def test_a_cancelled_stop_does_not_cut_the_restore_short(audition):
    """``run_async`` cancels a stop request that takes 60 s."""
    session, camilla, _owner = audition
    await _start(session, camilla)
    stop = asyncio.create_task(session.stop(reason="stop"))
    write_fader = camilla.set_volume_db

    async def cancel_the_stop(db: float, *, best_effort: bool = False) -> bool:
        stop.cancel()
        await asyncio.sleep(0.01)
        return await write_fader(db, best_effort=best_effort)

    camilla.set_volume_db = cancel_the_stop
    with pytest.raises(asyncio.CancelledError):
        await stop

    await wait_until(
        lambda: flock_held(dsp_apply.CANONICAL_DSP_WRITER_LOCK_PATH, missing=False) is False,
        timeout=5.0,
    )
    assert await camilla.get_volume_db() == pytest.approx(HOUSEHOLD_DB)


@pytest.mark.parametrize("failure", ["refused", "cancelled"])
async def test_an_update_that_fails_stops_the_tone(audition, caplog, failure: str):
    """The page takes the failed request for a stop, and sends none."""
    session, camilla, owner = audition
    caplog.set_level(logging.INFO, logger="jasper")
    await _start(session, camilla)
    update = asyncio.create_task(session.start_or_update(
        {"volume_floor_db": -30.0}, camilla_factory=lambda: camilla, idle_hold=no_hold,
    ))
    if failure == "refused":
        camilla.mute_accepted = False
    else:
        async def cancel_the_update(_muted: bool) -> None:
            camilla.mute_hook = None
            update.cancel()
            await asyncio.sleep(0)

        camilla.mute_hook = cancel_the_update

    with pytest.raises(RuntimeError if failure == "refused" else asyncio.CancelledError):
        await update

    assert owner.declared_level_db() == pytest.approx(HOUSEHOLD_DB)
    assert await camilla.get_volume_db() == pytest.approx(HOUSEHOLD_DB)
    assert flock_held(dsp_apply.CANONICAL_DSP_WRITER_LOCK_PATH, missing=False) is False
    assert event_field_maps(caplog, "sound.volume_floor_tone", action="stop") == [
        {"action": "stop", "reason": "update_failed", "status": "stopped"},
    ]
