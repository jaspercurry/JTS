# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The doctor's unit table: the failed/stuck sweep and the must-be-active rows."""
from __future__ import annotations

import pytest

from jasper.cli.doctor import _evidence, _shared, renderers, units
from jasper.cli.doctor._registry import registered_checks
from jasper.platform import service_units
from jasper.playback_state.music_sources import Source

from .doctor_test_support import _make_unit_states_fake

# The reason each unit's down state reported before the table existed.
_DOWN_REASON = {
    "jasper-input.service": "required_unit_inactive",
    "jasper-accessory-reconcile.path": "required_unit_inactive",
    "jasper-web.socket": "required_unit_inactive",
    "jasper-mux.service": "mux_not_active",
    "nqptp.service": "nqptp_not_active",
    "shairport-sync.service": "shairport_not_active",
    "librespot.service": "librespot_not_active",
    "bluealsa.service": "bluealsa_not_active",
    "bluealsa-aplay.service": "bluealsa_not_active",
}
_ROW_OF = {u.name: u.row for u in units.UNITS if u.row is not None}


@pytest.fixture
def unit_states(monkeypatch):
    monkeypatch.setattr(units, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(units, "source_intent_enabled", lambda _source: True)

    def seed(overrides=None, **kw):
        monkeypatch.setattr(
            _evidence, "read_unit_states", _make_unit_states_fake(overrides, **kw),
        )

    return seed


@pytest.mark.parametrize(
    "overrides, status, reason",
    [
        ({}, "ok", ""),
        ({"librespot.service": {"active_state": "failed", "n_restarts": 5}},
         "fail", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        # NRestarts is cumulative until reset-failed or a reboot.
        ({"jasper-voice.service": {"n_restarts": 2}},
         "ok", units.REASON_UNITS_RESTARTED),
        ({"jasper-fanin-coupling-auto.service": {"active_state": "failed"}},
         "fail", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        # `activating` is a oneshot's normal mid-pass state.
        ({"jasper-grouping-reconcile.service": {"active_state": "activating"}},
         "ok", ""),
        ({"jasper-voice.service": {"active_state": "activating"}},
         "fail", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        # Audio-path daemons have rows of their own: one fault, one row.
        ({"jasper-camilla.service": {"active_state": "failed"}}, "ok", ""),
        ({"jasper-outputd.service": {"active_state": "failed"}}, "ok", ""),
    ],
    ids=[
        "all-active", "failed", "restarts", "failed-oneshot",
        "oneshot-in-flight", "daemon-stuck", "camilla-not-swept",
        "outputd-not-swept",
    ],
)
def test_runtime_state_sweep(unit_states, overrides, status, reason):
    unit_states(overrides)

    result = units.check_service_runtime_state()

    assert (result.status, result.reason) == (status, reason)


def test_every_table_unit_is_on_the_batched_roster():
    """`evidence.unit_states()` reads only the roster; a unit off it is never
    in the batch and the sweep silently no-ops on it."""
    for unit in units.UNITS:
        assert unit.name in service_units.DOCTOR_UNIT_ROSTER, unit.name


def test_rows_cover_exactly_the_units_that_had_a_liveness_row():
    assert set(_ROW_OF) == set(_DOWN_REASON)


@pytest.mark.parametrize("unit", sorted(_DOWN_REASON))
@pytest.mark.parametrize("state", [
    {"active_state": "inactive"},
    {"active_state": "inactive", "load_state": "not-found"},
    {"active_state": "failed"},
    {"active_state": "activating"},
])
def test_a_down_unit_fails_its_row_with_its_reason(unit_states, unit, state):
    unit_states({unit: state})

    result = units.judge_row(_ROW_OF[unit])

    if _ROW_OF[unit].only_inactive and state["active_state"] != "inactive":
        # The sweep owns failed and stuck states.
        assert (result.status, result.reason) == ("ok", "")
    else:
        assert (result.status, result.reason) == ("fail", _DOWN_REASON[unit])


@pytest.mark.parametrize(
    "unit, state, reason",
    [
        ("jasper-input.service", "failed", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        ("jasper-input.service", "activating",
         units.REASON_UNITS_FAILED_OR_UNSTABLE),
        ("jasper-web.socket", "failed", units.REASON_UNITS_FAILED_OR_UNSTABLE),
        ("jasper-input.service", "inactive", "required_unit_inactive"),
    ],
)
def test_one_down_required_unit_is_one_core_fail_row(
    unit_states, unit, state, reason,
):
    unit_states({unit: {"active_state": state}})

    results = [
        c.func() for c in registered_checks(core_only=True, only="units")
    ]

    assert [(r.status, r.reason) for r in results if r.status == "fail"] == [
        ("fail", reason),
    ]


def test_a_row_with_no_unit_record_is_skipped(monkeypatch, unit_states):
    unit_states()
    monkeypatch.setattr(_evidence.evidence, "unit_state", lambda _unit: None)

    result = units.judge_row(units.BLUEALSA)

    assert (result.status, result.reason) == (
        "skipped", _shared.REASON_SYSTEMCTL_UNAVAILABLE,
    )


def test_a_row_judges_the_units_it_has_records_for(monkeypatch, unit_states):
    unit_states({"bluealsa.service": {"active_state": "inactive"}})
    real = _evidence.evidence.unit_state
    monkeypatch.setattr(
        _evidence.evidence, "unit_state",
        lambda unit: None if unit == "bluealsa-aplay.service" else real(unit),
    )

    result = units.judge_row(units.BLUEALSA)

    assert (result.status, result.reason) == ("fail", "bluealsa_not_active")


@pytest.mark.parametrize("unit", sorted(_DOWN_REASON))
def test_an_active_unit_passes_its_row(unit_states, unit):
    unit_states()

    assert units.judge_row(_ROW_OF[unit]).status == "ok"


@pytest.mark.parametrize(
    "row", [r for r in dict.fromkeys(_ROW_OF.values()) if r.stops_when_parked],
    ids=lambda r: r.label,
)
def test_a_parked_follower_is_ok_not_down(monkeypatch, unit_states, row):
    unit_states(default_active_state="inactive")
    monkeypatch.setattr(
        units, "parked_follower_result", _shared.parked_follower_result,
    )
    monkeypatch.setattr(
        _evidence.evidence, "parked_bonded_follower", lambda: True,
    )

    result = units.judge_row(row)

    assert (result.status, result.reason) == (
        "ok", _shared.REASON_PARKED_BONDED_FOLLOWER,
    )


@pytest.mark.parametrize(
    "row", [r for r in dict.fromkeys(_ROW_OF.values()) if r.source is not None],
    ids=lambda r: r.label,
)
def test_a_source_turned_off_is_ok_not_down(monkeypatch, unit_states, row):
    unit_states(default_active_state="inactive")
    monkeypatch.setattr(units, "source_intent_enabled", lambda _source: False)

    result = units.judge_row(row)

    assert (result.status, result.reason) == ("ok", _shared.REASON_SOURCE_OFF)


@pytest.mark.parametrize(
    "source, fails",
    # origin/main before the table: Spotify 1, AirPlay 3, Bluetooth 2. The
    # third AirPlay row was nqptp's, which kept no other half.
    [(Source.SPOTIFY, 1), (Source.AIRPLAY, 2), (Source.BLUETOOTH, 2)],
)
def test_an_unreadable_source_intent_fails_its_renderer_rows_only(
    monkeypatch, unit_states, source, fails,
):
    unit_states()
    monkeypatch.setattr(renderers, "parked_follower_result", lambda _label: None)

    def intent(asked):
        if asked == source:
            raise RuntimeError("bad source intent")
        return True

    monkeypatch.setattr(units, "source_intent_enabled", intent)
    monkeypatch.setattr(renderers, "source_intent_enabled", intent)
    rows = {
        Source.SPOTIFY: [renderers.check_librespot_binary],
        Source.AIRPLAY: [
            renderers.check_shairport_sync_ap2,
            renderers.check_airplay_advert_resolves,
        ],
        Source.BLUETOOTH: [
            renderers.check_bluetooth_radio,
            renderers.check_bluetooth_pairing_policy,
        ],
    }[source]
    results = [check() for check in rows] + [
        units.judge_row(row) for row in dict.fromkeys(_ROW_OF.values())
        if row.source == source
    ]

    invalid = [r for r in results if r.reason == _shared.REASON_SOURCE_INTENT_INVALID]
    assert [r.status for r in invalid].count("fail") == fails
    assert {r.status for r in invalid} <= {"fail", "skipped"}


@pytest.mark.parametrize("row", list(dict.fromkeys(_ROW_OF.values())),
                         ids=lambda r: r.label)
def test_no_systemctl_skips_the_row(unit_states, row):
    unit_states(unavailable=True)

    result = units.judge_row(row)

    assert (result.status, result.reason) == (
        "skipped", _shared.REASON_SYSTEMCTL_UNAVAILABLE,
    )


def test_the_deploy_gate_judges_exactly_these_units_down():
    """`--core` fails on these units being down, and only these; every unit
    in the table fails it when `failed` or stuck (the sweep is core)."""
    core = {c.label for c in registered_checks(core_only=True)}
    assert {
        name for name, row in _ROW_OF.items() if row.label in core
    } == {
        "jasper-input.service", "jasper-accessory-reconcile.path",
        "jasper-web.socket", "jasper-mux.service",
    }
    assert "check_service_runtime_state" in {
        c.func.__name__ for c in registered_checks(core_only=True)
    }
