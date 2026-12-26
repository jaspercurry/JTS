# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from jasper.local_sources import spotify_router
from jasper.mux import Mux, Source
from jasper.local_sources.spotify_router import Router


@pytest.fixture
def mux(tmp_path):
    return Mux(librespot_state_path=str(tmp_path / "librespot.state.env"))


def _mock_broker(*, ok: bool = True, rc: int = 0, error: str | None = None):
    """Stands in for restart_broker.manage_units."""
    captured: dict[str, list] = {"calls": []}

    def fake(*units, **kwargs):
        captured["calls"].append((units, kwargs))
        resp: dict = {"ok": ok, "action": kwargs.get("verb"), "units": list(units)}
        if not ok:
            if error is not None:
                resp["error"] = error
            else:
                resp["rc"] = rc
        return resp

    return fake, captured


def _stub_web_api_result(mux: Mux, ok: bool):
    mux._spotify_pause_via_web_api = AsyncMock(return_value=ok)


async def test_pause_spotify_web_api_succeeds_no_restart(mux):
    _stub_web_api_result(mux, ok=True)
    fake, captured = _mock_broker()
    with patch("jasper.platform.restart_broker.manage_units", side_effect=fake):
        await mux._pause(Source.SPOTIFY)
    assert captured["calls"] == [], (
        f"broker should not run on Web API success; saw: {captured['calls']}"
    )


async def test_pause_spotify_web_api_fails_escalates_to_active_only_restart(mux):
    _stub_web_api_result(mux, ok=False)
    fake, captured = _mock_broker(ok=True)
    with patch("jasper.platform.restart_broker.manage_units", side_effect=fake):
        await mux._pause(Source.SPOTIFY)
    assert len(captured["calls"]) == 1
    units, kwargs = captured["calls"][0]
    assert units == ("librespot.service",)
    assert kwargs["verb"] == "try-restart"


async def test_spotify_recovery_cannot_resurrect_concurrently_stopped_source(mux):
    """An Off or a park that lands before the restart must stay Off."""
    unit_active = False  # source coordinator won the race before broker call
    calls = []

    def fake_broker(*units, **kwargs):
        nonlocal unit_active
        calls.append((units, kwargs))
        if kwargs["verb"] == "restart":
            unit_active = True
        # systemctl try-restart is a successful no-op while inactive.
        return {"ok": True}

    with patch(
        "jasper.platform.restart_broker.manage_units",
        side_effect=fake_broker,
    ):
        assert await mux._spotify_force_restart_librespot() is True

    assert calls[0][1]["verb"] == "try-restart"
    assert unit_active is False


async def test_pause_spotify_restart_nonzero_does_not_raise(mux):
    _stub_web_api_result(mux, ok=False)
    fake, _ = _mock_broker(ok=False, rc=1)
    with patch("jasper.platform.restart_broker.manage_units", side_effect=fake):
        await mux._pause(Source.SPOTIFY)


async def test_pause_spotify_restart_broker_unavailable_does_not_raise(mux):
    """mux is not root, so it has no fallback."""
    _stub_web_api_result(mux, ok=False)
    fake, _ = _mock_broker(ok=False, error="restart broker unavailable: [Errno 2]")
    with patch("jasper.platform.restart_broker.manage_units", side_effect=fake):
        await mux._pause(Source.SPOTIFY)


class _FakeSpClient:
    def __init__(self, name: str, devices: list[dict], raises_on_pause=False):
        self.account = SimpleNamespace(name=name)
        self.sp = SimpleNamespace(
            devices=lambda: {"devices": devices},
            pause_playback=lambda device_id: self._do_pause(device_id),
        )
        self._raises_on_pause = raises_on_pause
        self.pause_calls: list[str] = []

    def _do_pause(self, device_id):
        self.pause_calls.append(device_id)
        if self._raises_on_pause:
            raise RuntimeError("simulated Web API pause failure")


def _attach_fake_router(mux: Mux, clients: list[_FakeSpClient]):
    """A real Router: its devices_named does the account walk under test."""
    mux._spotify_router = Router(
        clients={c.account.name: c for c in clients},
        default_name=clients[0].account.name if clients else "",
    )


async def test_web_api_prefers_active_device_when_available(mux, monkeypatch):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    active = _FakeSpClient("primary", [
        {"name": "JTS", "id": "jts-active", "is_active": True},
    ])
    _attach_fake_router(mux, [active])
    assert await mux._spotify_pause_via_web_api() is True
    assert active.pause_calls == ["jts-active"]


async def test_web_api_falls_through_to_inactive_device(mux, monkeypatch):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    inactive = _FakeSpClient("primary", [
        {"name": "JTS", "id": "jts-inactive", "is_active": False},
    ])
    _attach_fake_router(mux, [inactive])
    assert await mux._spotify_pause_via_web_api() is True
    assert inactive.pause_calls == ["jts-inactive"]


async def test_web_api_no_jts_device_at_all_returns_false(mux, monkeypatch):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    other = _FakeSpClient("primary", [
        {"name": "Phone", "id": "phone-1", "is_active": True},
    ])
    _attach_fake_router(mux, [other])
    assert await mux._spotify_pause_via_web_api() is False
    assert other.pause_calls == []


async def test_web_api_pause_exception_on_one_account_tries_next(
    mux, monkeypatch,
):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    bad = _FakeSpClient("primary", [
        {"name": "JTS", "id": "jts-1", "is_active": True},
    ], raises_on_pause=True)
    good = _FakeSpClient("secondary", [
        {"name": "JTS", "id": "jts-2", "is_active": True},
    ])
    _attach_fake_router(mux, [bad, good])
    assert await mux._spotify_pause_via_web_api() is True
    assert bad.pause_calls == ["jts-1"]
    assert good.pause_calls == ["jts-2"]


# See Router.devices_named for the bound on devices().

class _HangingSpClient:
    """A Spotify socket that never answers."""

    def __init__(self, name, devices, *, hang_on):
        import threading
        self.account = SimpleNamespace(name=name)
        self._release = threading.Event()
        self.pause_calls: list[str] = []

        def _devices():
            if hang_on == "devices":
                self._release.wait(timeout=10.0)
            return {"devices": devices}

        def _pause(device_id):
            self.pause_calls.append(device_id)
            if hang_on == "pause":
                self._release.wait(timeout=10.0)

        self.sp = SimpleNamespace(devices=_devices, pause_playback=_pause)

    def release(self):
        self._release.set()


@pytest.fixture
def _clamp_wait_for(monkeypatch):
    """Trips a hung pause_playback call in 0.1 s; the production bound is 5 s."""
    real_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout):
        return await real_wait_for(aw, timeout=0.1)

    import jasper.mux as _mux
    monkeypatch.setattr(_mux.asyncio, "wait_for", fast_wait_for)
    return real_wait_for


async def test_web_api_hung_devices_does_not_hang_tick(mux, monkeypatch):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    monkeypatch.setattr(spotify_router, "DEVICES_TIMEOUT_SEC", 0.1)
    hung = _HangingSpClient("primary", [
        {"name": "JTS", "id": "jts-hung", "is_active": True},
    ], hang_on="devices")
    good = _FakeSpClient("secondary", [
        {"name": "JTS", "id": "jts-good", "is_active": True},
    ])
    _attach_fake_router(mux, [hung, good])
    try:
        result = await asyncio.wait_for(
            mux._spotify_pause_via_web_api(), timeout=5.0,
        )
    finally:
        hung.release()
    assert result is True
    assert good.pause_calls == ["jts-good"]


async def test_web_api_hung_pause_does_not_hang_tick(
    mux, monkeypatch, _clamp_wait_for,
):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    hung = _HangingSpClient("primary", [
        {"name": "JTS", "id": "jts-hung", "is_active": True},
    ], hang_on="pause")
    good = _FakeSpClient("secondary", [
        {"name": "JTS", "id": "jts-good", "is_active": True},
    ])
    _attach_fake_router(mux, [hung, good])
    real_wait_for = _clamp_wait_for
    try:
        result = await real_wait_for(
            mux._spotify_pause_via_web_api(), timeout=5.0,
        )
    finally:
        hung.release()
    assert result is True
    assert hung.pause_calls == ["jts-hung"]
    assert good.pause_calls == ["jts-good"]


async def test_web_api_pause_reaches_an_account_linked_after_an_empty_start(
    mux, tmp_path, monkeypatch,
):
    monkeypatch.setenv("JASPER_SPEAKER_NAME", "JTS")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "a" * 32)
    monkeypatch.setenv("JASPER_SPOTIFY_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(spotify_router, "_REFRESH_MIN_INTERVAL_SEC", 0.0)
    linked = _FakeSpClient("primary", [
        {"name": "JTS", "id": "jts-1", "is_active": True},
    ])
    clients: dict = {}
    monkeypatch.setattr(
        spotify_router, "build_clients",
        lambda _registry, **_: spotify_router.BuildResult(
            clients=dict(clients), statuses=[], default_name="primary",
        ),
    )

    assert await mux._spotify_pause_via_web_api() is False
    clients["primary"] = linked
    assert await mux._spotify_pause_via_web_api() is True
    assert linked.pause_calls == ["jts-1"]


async def test_hung_router_refresh_falls_back_to_librespot_restart(mux, monkeypatch):
    monkeypatch.setattr("jasper.mux.SPOTIFY_PAUSE_TIMEOUT_SEC", 0.05)
    _attach_fake_router(mux, [])

    async def never_returns() -> bool:
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(mux._spotify_router, "refresh_if_empty", never_returns)
    fake, captured = _mock_broker(ok=True)
    with patch("jasper.platform.restart_broker.manage_units", side_effect=fake):
        await asyncio.wait_for(mux._pause(Source.SPOTIFY), timeout=1.0)

    assert [kwargs["verb"] for _units, kwargs in captured["calls"]] == ["try-restart"]
