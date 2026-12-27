# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for jasper.control.debug_control — the write/restart side of the
debug toggle. The restart broker and the self-quiet timer are stubbed so the
logic is exercised without side effects.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from jasper.platform import debug_mode
from jasper.control import debug_control, service_restart
from jasper.platform.env_file import read_env_file

from tests.control_server_fixtures import (
    _explicit_passive_output_topology,
    _isolate_household_secret,
    _post,
    server_with_coordinator,
)

_IMPORTED_FIXTURES = (
    _explicit_passive_output_topology,
    _isolate_household_secret,
    server_with_coordinator,
)

NOW = 1_000_000.0
TTL = debug_mode.DEFAULT_TTL_SEC


@pytest.fixture
def dc(tmp_path, monkeypatch):
    """Isolate debug_control: temp env file, recorded restarts on a speaker where
    voice may run, stubbed self-quiet timer, restored 'jasper' logger level."""
    path = str(tmp_path / "debug.env")
    monkeypatch.setattr(debug_mode, "DEBUG_FILE", path)
    restarts: list[str] = []
    monkeypatch.setattr(service_restart, "read_active_provider", lambda: "openai")
    monkeypatch.setattr(service_restart, "bonded_follower_active", lambda: False)
    monkeypatch.setattr(
        service_restart, "manage_units",
        lambda *units, **_kwargs: restarts.extend(units) or {"ok": True},
    )
    monkeypatch.setattr(
        debug_mode, "_make_timer",
        lambda d, fn: SimpleNamespace(start=lambda: None, cancel=lambda: None),
    )
    monkeypatch.setattr(debug_mode, "_self_quiet_timer", None, raising=False)
    lg = logging.getLogger("jasper")
    before = lg.level
    yield SimpleNamespace(path=path, restarts=restarts)
    lg.setLevel(before)


def _env(path) -> dict[str, str]:
    return read_env_file(path)


def test_set_debug_voice_writes_and_restarts(dc):
    st, _restart = debug_control.set_debug("voice", True, now=NOW)
    env = _env(dc.path)
    assert env["JASPER_DEBUG_VOICE"] == "1"
    assert env[debug_mode.EXPIRES_KEY] == str(int(NOW + TTL))
    assert "voice" in st.active
    assert dc.restarts == ["jasper-voice.service"]


@pytest.mark.parametrize(("provider", "parked"), [("", False), ("openai", True)])
def test_set_debug_does_not_start_a_voice_daemon_that_must_stay_off(
    dc, monkeypatch, provider, parked,
):
    monkeypatch.setattr(service_restart, "read_active_provider", lambda: provider)
    monkeypatch.setattr(service_restart, "bonded_follower_active", lambda: parked)
    st, restart = debug_control.set_debug("voice", True, now=NOW)
    assert "voice" in st.active
    assert restart is service_restart.RestartOutcome.SKIPPED
    assert dc.restarts == []


def test_set_debug_control_is_inprocess_no_restart(dc):
    logging.getLogger("jasper").setLevel(logging.INFO)
    debug_control.set_debug("control", True, now=NOW)
    assert logging.getLogger("jasper").level == logging.DEBUG
    assert dc.restarts == []          # control never restarts itself


def test_set_debug_disable_last_clears_expiry(dc):
    debug_control.set_debug("voice", True, now=NOW)
    debug_control.set_debug("voice", False, now=NOW)
    env = _env(dc.path)
    assert env["JASPER_DEBUG_VOICE"] == "0"
    assert env[debug_mode.EXPIRES_KEY] == ""


def test_set_debug_unknown_raises(dc):
    with pytest.raises(ValueError):
        debug_control.set_debug("bogus", True, now=NOW)


def test_enabling_after_expiry_does_not_revive_the_expired_flag(dc):
    """The expired flag stays on disk (nothing clears it at expiry); a later
    toggle must not carry it into the new window."""
    debug_control.set_debug("voice", True, now=NOW)
    later = NOW + TTL + 1
    st, _ = debug_control.set_debug("aec", True, now=later)
    assert st.active == frozenset({"aec"})
    assert _env(dc.path)["JASPER_DEBUG_VOICE"] == "0"


def test_snapshot_reports_nothing_active_after_expiry(dc):
    debug_control.set_debug("aec", True, now=NOW)
    snap = debug_control.snapshot(now=NOW)
    assert snap["any_active"] is True
    assert snap["remaining_sec"] == pytest.approx(TTL, abs=1)
    later = debug_control.snapshot(now=NOW + TTL + 1)
    assert [s["enabled"] for s in later["subsystems"]] == [False] * len(
        debug_mode.SUBSYSTEMS
    )
    assert later["any_active"] is False
    assert later["expires_at"] is None
    assert later["remaining_sec"] == 0


@pytest.mark.parametrize(
    "broker_ok, expected_status",
    [(False, 502), (True, 202)],
)
def test_post_debug_answers_through_the_broker_result_helper(
    dc, monkeypatch, server_with_coordinator, broker_ok, expected_status,
):
    """POST /debug's restart goes through the broker envelope: refused is 502
    with a code and ``intent_saved``, ok is 202 with the snapshot."""
    monkeypatch.setattr(
        service_restart, "manage_units", lambda *_units, **_kwargs: {"ok": broker_ok},
    )

    base, _fake = server_with_coordinator
    status, body = _post(f"{base}/debug", {"subsystem": "voice", "enabled": True})

    assert status == expected_status
    if broker_ok:
        assert body["subsystems"]
    else:
        assert body["code"] == "debug_restart_failed"
        assert body.get("ok") is not True
        assert body["intent_saved"] is True
