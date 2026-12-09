# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Handoff transaction tests against its concrete carrier I/O boundary.

Tests below `_warnings` also drive `VolumeHandoff` through the coordinator
(`VolumeCoordinator.set_listening_level`), for guard behavior a synthetic
carrier can't reach.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from tests._log_events import event_field_maps, parse_event
from tests.volume_coordinator_fixtures import (
    _assert_persisted,
    _coord,
    pushes as pushes,
)

from jasper.playback_state.music_sources import Source
from jasper.audio_routes.volume_curve import percent_to_db
from jasper.audio_control.volume_handoff import VolumeHandoff
from jasper.service_state.volume_persistence import VolumePersistence
from jasper.audio_control.volume_state import VolumeState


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


async def test_handoff_finalize_honors_mute_landed_after_prepare(carrier):
    """A remote mute between prepare and finalize must keep the new lane silent."""
    owner, cam, persistence = carrier
    persistence.save_listening_level(60)
    handoff = await owner.prepare_source_handoff(
        Source.SPOTIFY, Source.AIRPLAY, reason="manual",
    )
    assert handoff.ok

    # jasper-control handling the remote while mux owns this coordinator's
    # source-transition sequence.
    persistence.save_mute_state(60, "remote-mute")

    assert await owner.finalize_source_handoff(handoff) is True
    assert cam.set_calls[-1] == pytest.approx(percent_to_db(0))
    assert cam.mute_calls[-1] is True


async def test_handoff_catches_lower_level_during_guard_settle(carrier):
    """If the user lowers volume while Camilla is settling, handoff
    catches down before mux opens the target lane."""
    owner, cam, persistence = carrier
    persistence.save_listening_level(50)
    original_set_camilla_db = owner._set_camilla_db
    lowered = False

    async def set_and_lower_once(db, *, context, persist):
        nonlocal lowered
        ok = await original_set_camilla_db(db, context=context, persist=persist)
        if context == "source_handoff_guard" and not lowered:
            persistence.save_listening_level(20, mark_user_change=True)
            lowered = True
        return ok

    owner._set_camilla_db = set_and_lower_once

    handoff = await owner.prepare_source_handoff(
        Source.SPOTIFY, Source.AIRPLAY, reason="manual",
    )

    assert handoff.ok
    assert handoff.level == 20
    assert handoff.guard_db == pytest.approx(percent_to_db(20))
    assert cam.set_calls[-1] == pytest.approx(percent_to_db(20))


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


@pytest.mark.parametrize("source", [Source.SPOTIFY, Source.BLUETOOTH])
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
    carrier, source, level, live_db, saved_db, muted, include_live,
    write_ok, expected, writes,
):
    owner, cam, persistence = carrier
    cam.db, cam.muted = live_db, muted
    persistence.save_now(saved_db)
    owner._set_camilla_db.side_effect = None
    owner._set_camilla_db.return_value = write_ok

    assert await owner.confirm_push_mode_carrier_with_mutation(
        source, level, context="test_confirm", include_live_guard=include_live,
    ) == expected
    assert [call.args[0] for call in owner._set_camilla_db.await_args_list] == writes
    owner._set_camilla.assert_not_awaited()


@pytest.mark.parametrize("push_ok", [True, False])
async def test_finalize_catches_a_lower_level_before_repush(carrier, push_ok):
    owner, cam, persistence = carrier
    persistence.save_listening_level(60)
    handoff = await owner.prepare_source_handoff(
        Source.AIRPLAY, Source.SPOTIFY, reason="manual",
    )
    persistence.save_listening_level(20)

    async def push(source, level):
        assert cam.db == pytest.approx(percent_to_db(20))
        assert (source, level) == (Source.SPOTIFY, 20)
        return push_ok

    owner._push_source.side_effect = push
    assert await owner.finalize_source_handoff(handoff)
    assert cam.db == pytest.approx(0.0 if push_ok else percent_to_db(20))
    owner._set_camilla.assert_not_awaited()


@pytest.mark.parametrize("prev", [Source.SPOTIFY, Source.AIRPLAY])
async def test_abort_restores_the_previous_carrier_from_fresh_intent(carrier, prev):
    owner, cam, persistence = carrier
    persistence.save_listening_level(60)
    handoff = await owner.prepare_source_handoff(prev, Source.USBSINK, reason="manual")
    persistence.save_listening_level(20)

    assert await owner.abort_source_handoff(handoff)
    if prev == Source.SPOTIFY:
        assert cam.db == pytest.approx(0.0)
        owner._set_camilla.assert_not_awaited()
    else:
        owner._set_camilla.assert_awaited_once_with(20)
        assert cam.db == pytest.approx(percent_to_db(20))


async def test_guard_settle_bounds_continuous_catchdown(carrier, monkeypatch):
    owner, cam, persistence = carrier
    persistence.save_listening_level(90)
    waits = []

    async def sleep(delay):
        waits.append(delay)
        persistence.save_listening_level(persistence.load().listening_level - 10)

    monkeypatch.setattr("jasper.audio_control.volume_handoff.asyncio.sleep", sleep)
    owner._handoff_settle_sec = 0.45
    handoff = await owner.prepare_source_handoff(
        Source.SPOTIFY, Source.AIRPLAY, reason="manual",
    )
    assert not handoff.ok
    assert handoff.detail == "camilla_guard_catchdown_failed"
    assert handoff.level == 50
    assert handoff.settled_ms == 1800
    assert waits == [0.45] * 4
    assert cam.set_calls == pytest.approx([percent_to_db(n) for n in (90, 80, 70, 60)])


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
    """Operator-facing prose warnings, whichever volume module words them."""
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
    pushes.ok[Source.SPOTIFY] = False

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
    pushes, cam, source: Source, guard_confirmed: bool, caplog,
) -> None:
    """Refuse the source push; an unconfirmed guard is Camilla refusing the
    mute half, so the guard's dB and context still show."""
    pushes.ok[source] = False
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


@pytest.mark.parametrize(
    ("source", "active_key", "context"),
    [
        (Source.SPOTIFY, "spotactive", "dispatch_spotify_degraded"),
        (Source.BLUETOOTH, "btactive", "dispatch_bluetooth_degraded"),
    ],
)
@pytest.mark.parametrize("guard_confirmed", [True, False])
async def test_push_dispatch_failure_guard_preserves_guard_and_warning(
    tmp_path,
    caplog,
    pushes,
    source: Source,
    active_key: str,
    context: str,
    guard_confirmed: bool,
):
    coord, cam, persistence = _coord(tmp_path, active={active_key: True}, level=70)
    persistence.save_now(-7.5)
    _refuse_push_and_guard(pushes, cam, source, guard_confirmed, caplog)
    level = 25
    guard_db = percent_to_db(level)

    await coord.set_listening_level(level)

    _assert_guard(
        cam, caplog, persistence,
        guard_db=guard_db, context=context, confirmed=guard_confirmed,
    )
    _assert_push_failure_warning(
        caplog,
        guard_confirmed=guard_confirmed,
        unconfirmed_warning=(
            f"{source.value} volume dispatch failed and camilla guard could "
            f"not be confirmed for {guard_db:.1f} dB"
        ),
    )
