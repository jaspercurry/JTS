# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from tests._log_events import event_field_maps, parse_event
from tests.volume_coordinator_fixtures import (
    _assert_persisted,
    _coord,
    _FakeBackend,
    pushes as pushes,
)

from jasper.local_sources.music_sources import Source
from jasper.volume.volume_coordinator import VolumeCoordinator
from jasper.volume.volume_curve import percent_to_db
from jasper.volume.volume_handoff import VolumeHandoff
from jasper.volume.volume_persistence import VolumePersistence
from jasper.volume.volume_state import VolumeState


@pytest.fixture
def carrier(tmp_path):
    persistence = VolumePersistence(str(tmp_path / "speaker_volume.json"))
    cam = SimpleNamespace(db=0.0, muted=False, set_calls=[], mute_calls=[])

    async def write_guard(db, *, context, persist):
        cam.db = db
        cam.set_calls.append(db)
        if persist:
            persistence.save_now(db)
        return True

    async def write_level(level):
        cam.muted = level == 0
        cam.mute_calls.append(cam.muted)
        return await write_guard(percent_to_db(level), context="set_camilla", persist=True)

    owner = VolumeHandoff(
        effective_level=lambda: VolumeState.from_record(persistence.load()).effective_percent,
        read_carrier=AsyncMock(side_effect=lambda: (cam.db, cam.muted)),
        persisted_carrier=lambda: persistence.load().main_volume_db,
        write_guard=AsyncMock(side_effect=write_guard),
        push_source=AsyncMock(return_value=True),
        write_level=AsyncMock(side_effect=write_level),
        handoff_settle_sec=0.0,
        push_settle_sec=0.0,
    )
    return owner, cam, persistence


async def test_handoff_spotify_to_airplay_guards_camilla_before_gate(carrier):
    """Push-mode → camilla-master handoff lowers Camilla before mux
    exposes the AirPlay lane."""
    owner, cam, persistence = carrier
    persistence.save_listening_level(50)

    handoff = await owner.prepare_source_handoff(
        Source.SPOTIFY, Source.AIRPLAY, reason="manual",
    )

    assert handoff.ok
    assert handoff.guard_db == pytest.approx(percent_to_db(50))
    assert cam.set_calls[-1] == pytest.approx(percent_to_db(50))


@pytest.mark.parametrize(("command", "args", "landed"), [
    ("set_listening_level", (20,), (percent_to_db(20), False)),
    ("mute", (), (percent_to_db(0), True)),
], ids=["lower", "mute"])
async def test_a_level_asked_for_during_a_handoff_lands_after_it(tmp_path, command, args, landed):
    """Two daemons, one record: the handoff reads the level once because no
    writer can pass the lease that the mux holds."""
    mux, cam, persistence = _coord(tmp_path, level=60)
    control = VolumeCoordinator(
        camilla=cam, persistence=VolumePersistence(str(persistence.path)), backend=_FakeBackend())

    async with mux.source_handoff_operation():
        handoff = await mux.prepare_source_handoff(Source.SPOTIFY, Source.AIRPLAY, reason="manual")
        asked = asyncio.create_task(getattr(control, command)(*args))
        done, _ = await asyncio.wait({asked}, timeout=0.1)
        assert not done
        assert await mux.finalize_source_handoff(handoff)
        assert (cam._db, cam.muted) == (pytest.approx(percent_to_db(60)), False)

    await asked
    assert (cam._db, cam.muted) == (pytest.approx(landed[0]), landed[1])


async def test_the_guard_settles_before_the_lane_opens(carrier, monkeypatch):
    """The mux opens the lane when prepare returns, and Camilla ramps down for 400 ms."""
    owner, cam, persistence = carrier
    persistence.save_listening_level(50)
    waits = []

    async def sleep(delay):
        waits.append((delay, cam.db))

    monkeypatch.setattr("jasper.volume.volume_handoff.asyncio.sleep", sleep)
    owner._handoff_settle_sec = 0.45

    handoff = await owner.prepare_source_handoff(Source.SPOTIFY, Source.AIRPLAY, reason="manual")

    assert handoff.settled_ms == 450
    assert waits == [(0.45, pytest.approx(percent_to_db(50)))]


async def test_a_quieter_carrier_rises_to_the_level_after_the_lane_opens(carrier):
    owner, cam, persistence = carrier
    persistence.save_listening_level(60)
    cam.db = percent_to_db(20)

    handoff = await owner.prepare_source_handoff(Source.SPOTIFY, Source.AIRPLAY, reason="manual")
    assert cam.db == pytest.approx(percent_to_db(20))

    assert await owner.finalize_source_handoff(handoff)
    assert cam.db == pytest.approx(percent_to_db(60))


async def test_handoff_airplay_to_spotify_pushes_before_finalize(carrier):
    """Camilla-master → push-mode handoff pushes the source volume
    before mux opens the source, then finalize pins Camilla to 0 dB."""
    owner, cam, persistence = carrier
    persistence.save_listening_level(60)
    cam.db = percent_to_db(60)
    persistence.save_now(cam.db)

    handoff = await owner.prepare_source_handoff(
        Source.AIRPLAY, Source.SPOTIFY, reason="manual",
    )

    assert handoff.ok
    assert handoff.push_ok is True
    assert owner._push_source.await_args_list == [call(Source.SPOTIFY, 60)]
    await owner.finalize_source_handoff(handoff)
    assert cam.set_calls[-1] == pytest.approx(0.0)


async def test_handoff_push_failure_keeps_camilla_guarded(carrier):
    """If a push-mode source cannot accept volume, handoff degrades
    safe by keeping downstream Camilla at the canonical guard."""
    owner, cam, persistence = carrier
    persistence.save_listening_level(40)
    cam.db = percent_to_db(40)
    persistence.save_now(cam.db)

    owner._push_source.return_value = False
    handoff = await owner.prepare_source_handoff(
        Source.AIRPLAY, Source.SPOTIFY, reason="manual",
    )

    assert handoff.result == "degraded_safe"
    assert handoff.push_ok is False
    assert cam.set_calls[-1] == pytest.approx(percent_to_db(40))
    await owner.finalize_source_handoff(handoff)
    assert cam.set_calls[-1] == pytest.approx(percent_to_db(40))


@pytest.mark.parametrize(
    "level,live_db,saved_db,muted,include_live,write_ok,expected,writes",
    [
        (0, 0.0, 0.0, False, False, True, (True, True), [percent_to_db(0)]),
        (50, 0.0, 0.0, False, True, True, (True, False), []),
        (50, -20.0, 0.0, False, False, True, (True, False), []),
        (50, -20.0, 0.0, False, True, True, (True, True), [0.0]),
        (50, 0.0, -20.0, False, False, True, (True, True), [0.0]),
        (50, 0.0, 0.0, True, False, True, (True, True), [0.0]),
        (50, -20.0, -20.0, False, True, False, (False, False), [0.0]),
    ],
)
async def test_push_confirmation_reports_only_completed_carrier_changes(
    carrier, level, live_db, saved_db, muted, include_live,
    write_ok, expected, writes,
):
    owner, cam, persistence = carrier
    cam.db, cam.muted = live_db, muted
    persistence.save_now(saved_db)
    owner._set_camilla_db.side_effect = None
    owner._set_camilla_db.return_value = write_ok

    assert await owner.confirm_push_mode_carrier_with_mutation(
        Source.SPOTIFY, level, context="test_confirm",
        include_live_guard=include_live,
    ) == expected
    assert [call.args[0] for call in owner._set_camilla_db.await_args_list] == writes
    owner._set_camilla.assert_not_awaited()


@pytest.mark.parametrize("prev", [Source.SPOTIFY, Source.AIRPLAY])
async def test_abort_restores_the_previous_carrier(carrier, prev):
    owner, cam, persistence = carrier
    persistence.save_listening_level(60)
    handoff = await owner.prepare_source_handoff(prev, Source.USBSINK, reason="manual")

    assert await owner.abort_source_handoff(handoff)
    if prev == Source.SPOTIFY:
        assert cam.db == pytest.approx(0.0)
        owner._set_camilla.assert_not_awaited()
    else:
        owner._set_camilla.assert_awaited_once_with(60)
        assert cam.db == pytest.approx(percent_to_db(60))


@pytest.mark.parametrize("guard_ok", [True, False])
async def test_push_failure_returns_guard_result(carrier, guard_ok):
    owner, _, persistence = carrier
    persistence.save_now(-7.5)
    owner._set_camilla_db.side_effect = None
    owner._set_camilla_db.return_value = guard_ok

    assert await owner.guard_camilla_after_push_failure(
        25, context="test_push",
        warning_prefix="push failed", guarded_warning_suffix="; guarded",
    ) is guard_ok
    owner._set_camilla_db.assert_awaited_once_with(
        percent_to_db(25), context="test_push", persist=True,
    )


# ---------- push_or_guard: dispatch-time guard failures ---------------------


def _warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("jasper")
        and record.levelno >= logging.WARNING
        and parse_event(record.getMessage()) is None
    ]


async def test_push_mode_zero_sets_final_mute_after_source_push(tmp_path, pushes):
    coord, cam, persistence = _coord(tmp_path, active={"spotactive": True})

    await coord.set_listening_level(0)

    assert pushes.spotify == [0]
    assert cam.mute_calls[-1] is True
    assert cam.set_calls[-1] == pytest.approx(percent_to_db(0))
    _assert_persisted(persistence, db=percent_to_db(0))


async def test_push_mode_nonzero_clears_stale_final_mute(tmp_path, pushes):
    coord, cam, _ = _coord(tmp_path, active={"spotactive": True}, db=-50.0)
    cam.muted = True

    await coord.set_listening_level(75)

    assert pushes.spotify == [75]
    assert cam.events[-2:] == [
        ("volume", pytest.approx(0.0)),
        ("mute", False),
    ]


async def test_set_volume_spotify_failure_updates_camilla_guard(tmp_path, pushes):
    """If the active push source cannot accept volume, normal user
    volume changes still keep the audible path guarded by Camilla."""
    coord, cam, _ = _coord(tmp_path, active={"spotactive": True})
    pushes.ok = False

    await coord.set_listening_level(25)

    assert cam.set_calls[-1] == pytest.approx(percent_to_db(25))


def _assert_push_failure_warning(
    caplog, *, guard_confirmed: bool, unconfirmed_warning: str,
) -> None:
    if not guard_confirmed:
        assert _warnings(caplog) == [unconfirmed_warning]
        return
    assert len(_warnings(caplog)) == 1


def _refuse_push_and_guard(
    pushes, cam, guard_confirmed: bool, caplog,
) -> None:
    """Refuse the source push; an unconfirmed guard is Camilla refusing the
    mute half, so the guard's dB and context still show."""
    pushes.ok = False
    cam.mute_accepted = guard_confirmed
    caplog.set_level(logging.DEBUG, logger="jasper")


def _assert_guard(cam, caplog, persistence, *, guard_db, context, confirmed):
    """One guard write at ``guard_db`` under ``context``; persisted once it
    is confirmed, never before."""
    assert cam.set_calls == [pytest.approx(guard_db)]
    assert event_field_maps(caplog, "volume.main_mute") == [{
        "muted": "false",
        "context": context,
        "result": "accepted" if confirmed else "failed",
    }]
    _assert_persisted(persistence, db=round(guard_db, 2) if confirmed else -7.5)


@pytest.mark.parametrize("guard_confirmed", [True, False])
async def test_push_dispatch_failure_guard_preserves_guard_and_warning(
    tmp_path,
    caplog,
    pushes,
    guard_confirmed: bool,
):
    coord, cam, persistence = _coord(tmp_path, active={"spotactive": True}, level=70)
    persistence.save_now(-7.5)
    _refuse_push_and_guard(pushes, cam, guard_confirmed, caplog)
    level = 25
    guard_db = percent_to_db(level)

    await coord.set_listening_level(level)

    _assert_guard(
        cam, caplog, persistence,
        guard_db=guard_db, context="dispatch_spotify_degraded",
        confirmed=guard_confirmed,
    )
    _assert_push_failure_warning(
        caplog,
        guard_confirmed=guard_confirmed,
        unconfirmed_warning=(
            "spotify volume dispatch failed and camilla guard could "
            f"not be confirmed for {guard_db:.1f} dB"
        ),
    )
