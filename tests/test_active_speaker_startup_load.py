# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging

import pytest

import jasper.active_speaker.startup_load as startup_load_mod
from tests._log_events import event_fields, event_records


def _record_reconcile_triggers(monkeypatch, *, response: dict) -> list[dict]:
    calls: list[dict] = []

    def fake_manage_units(*units: str, **kwargs):
        calls.append({"units": units, **kwargs})
        return response

    monkeypatch.setattr(startup_load_mod, "manage_units", fake_manage_units)
    return calls


@pytest.mark.parametrize(
    ("response", "expected_error"),
    [
        ({"ok": False, "rc": 3}, "rc=3"),
        (
            {"ok": False, "error": "restart broker unavailable"},
            "restart broker unavailable",
        ),
    ],
    ids=["rc_only", "multiword_error"],
)
def test_startup_load_reconcile_trigger_warns_on_failed_broker_start(
    monkeypatch,
    caplog,
    response: dict,
    expected_error: str,
) -> None:
    calls = _record_reconcile_triggers(monkeypatch, response=response)
    caplog.set_level(logging.INFO, logger=startup_load_mod.logger.name)

    startup_load_mod._trigger_audio_hardware_reconcile(source="unit_test")

    assert calls == [{
        "units": (startup_load_mod.AUDIO_HARDWARE_RECONCILE_UNIT,),
        "verb": "start",
        "reason": "unit_test",
        "no_block": False,
        "timeout": 15.0,
    }]
    fields = event_fields(
        caplog, "active_speaker.audio_hardware_reconcile_trigger_failed"
    )
    # The whole free-text error survives — this is the field a hand-rolled,
    # unquoted `error=%s` would have truncated at its first space.
    assert fields["error"] == expected_error
    assert (
        event_records(caplog, "active_speaker.audio_hardware_reconcile_triggered")
        == []
    )
