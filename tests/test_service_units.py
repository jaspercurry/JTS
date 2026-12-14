# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper.platform.service_units: the shared ``systemctl show`` reader and its
record predicates (ADR-0233 rule 1 — one parser, one roster)."""
from __future__ import annotations

import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from jasper.platform import service_units


@pytest.mark.parametrize(
    ("record", "loaded", "active", "activating"),
    [
        (None, False, False, False),
        ({}, False, False, False),
        ({"load_state": "loaded", "active_state": "active"}, True, True, False),
        ({"load_state": "loaded", "active_state": "activating"}, True, False, True),
        ({"load_state": "loaded", "active_state": "inactive"}, True, False, False),
        ({"load_state": "loaded", "active_state": "failed"}, True, False, False),
        ({"load_state": "not-found", "active_state": "inactive"}, False, False, False),
    ],
    ids=["absent", "empty", "active", "activating", "inactive", "failed", "not-found"],
)
def test_unit_predicates_match_read_unit_states_record_shape(
    record, loaded, active, activating,
):
    """``unit_loaded``/``unit_active``/``unit_activating`` read the same
    ``load_state``/``active_state`` fields ``unit_failed`` does, and are
    None-safe the same way (a missing/empty record is every predicate's
    False, never a crash)."""
    assert service_units.unit_loaded(record) is loaded
    assert service_units.unit_active(record) is active
    assert service_units.unit_activating(record) is activating


@pytest.mark.parametrize(
    ("record", "code"),
    [
        (None, "missing"),
        ({}, None),
        ({"load_state": "not-found", "active_state": "inactive"}, "missing"),
        (
            {"load_state": "loaded", "unit_file_state": "disabled",
             "active_state": "inactive"},
            "not_enabled",
        ),
        (
            {"load_state": "loaded", "unit_file_state": "enabled",
             "active_state": "inactive"},
            "inactive",
        ),
        (
            {"load_state": "loaded", "unit_file_state": "enabled",
             "active_state": "activating"},
            "starting",
        ),
        (
            {"load_state": "loaded", "unit_file_state": "enabled",
             "active_state": "reloading"},
            "starting",
        ),
        (
            {"load_state": "loaded", "unit_file_state": "enabled",
             "active_state": "failed"},
            "inactive",
        ),
        (
            {"load_state": "loaded", "unit_file_state": "enabled",
             "active_state": "active"},
            None,
        ),
        (
            {"load_state": "error", "unit_file_state": "enabled",
             "active_state": "inactive"},
            "inactive",
        ),
    ],
    ids=[
        "absent", "empty", "not-found", "not-enabled", "loaded-inactive",
        "activating", "reloading", "failed", "active", "load-state-error",
    ],
)
def test_unit_not_running_reads_the_unit_record(record, code):
    """The one classification :mod:`jasper.control.audio_health` and
    jasper-doctor's ``service_state_failure`` share for "this unit is not
    doing its job"."""
    assert service_units.unit_not_running(record) == code


# The two cases jasper.web._unit_snapshot's now-retired parser pinned that
# read_unit_states' own contract did not yet have a test for (ADR-0233 rule
# 1 fold-in): tolerating systemctl's returncode 1 for a partially-answered
# batch, and failing closed (None) when the call itself never completes.


def test_read_unit_states_tolerates_returncode_one_with_partial_output(monkeypatch):
    """systemctl show exits 1 when a requested unit is not found, but still
    emits Id=/LoadState=/... for every unit it does have an answer for."""
    monkeypatch.setattr(
        service_units.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=1,
            stdout="Id=a.service\nLoadState=loaded\nActiveState=active\n",
            stderr="Unit b.service could not be found.",
        ),
    )

    states = service_units.read_unit_states(("a.service", "b.service"))

    assert states is not None
    assert states["a.service"]["active_state"] == "active"
    assert "b.service" not in states


def test_read_unit_states_is_none_when_systemctl_exits_unexpectedly(monkeypatch):
    monkeypatch.setattr(
        service_units.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=2, stdout="", stderr="boom"),
    )

    assert service_units.read_unit_states(("a.service",)) is None


def test_read_unit_states_is_none_when_the_subprocess_itself_fails(monkeypatch):
    def fail(*_a, **_k):
        raise subprocess.TimeoutExpired("systemctl", 2)

    monkeypatch.setattr(service_units.subprocess, "run", fail)

    assert service_units.read_unit_states(("a.service",)) is None


@pytest.mark.parametrize(
    ("record", "is_none"),
    [
        (None, True),
        ({}, True),
        ({"active_enter_timestamp_monotonic": None}, True),
        ({"active_enter_timestamp_monotonic": 0}, True),
        ({"active_enter_timestamp_monotonic": -1}, True),
    ],
    ids=["absent", "empty", "unset", "zero", "negative"],
)
def test_unit_uptime_sec_is_none_without_a_usable_timestamp(record, is_none):
    assert (service_units.unit_uptime_sec(record) is None) is is_none


def test_unit_uptime_sec_reads_the_monotonic_clock_shared_with_systemd():
    now_us = time.clock_gettime(time.CLOCK_MONOTONIC) * 1e6
    started_us = int(now_us - 90.0 * 1e6)

    uptime = service_units.unit_uptime_sec(
        {"active_enter_timestamp_monotonic": started_us}
    )

    assert uptime == pytest.approx(90.0, abs=1.0)


@pytest.mark.parametrize("returncode", [0, 1])
def test_run_journalctl_json_builds_argv_and_parses_object_rows(
    monkeypatch, returncode,
):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(
            returncode=returncode,
            stdout="\n".join((
                json.dumps({"_SYSTEMD_UNIT": "a.service", "MESSAGE": "one"}),
                "not json",
                json.dumps(["not", "an", "object"]),
            )),
            stderr="",
        )

    monkeypatch.setattr(service_units.subprocess, "run", fake_run)

    rows = service_units.run_journalctl_json(
        ("a", "b"),
        since="@1.000",
        until="@2.000",
        output_fields=("_SYSTEMD_UNIT", "MESSAGE"),
        timeout=7.5,
    )

    assert rows == [{"_SYSTEMD_UNIT": "a.service", "MESSAGE": "one"}]
    assert calls == [(
        [
            "journalctl", "-u", "a", "-u", "b",
            "--since", "@1.000", "--until", "@2.000",
            "--no-pager", "-o", "json",
            "--output-fields=_SYSTEMD_UNIT,MESSAGE",
        ],
        {
            "capture_output": True,
            "text": True,
            "timeout": 7.5,
            "check": False,
        },
    )]


def test_run_journalctl_json_preserves_failure_code_and_bounds_stderr(monkeypatch):
    monkeypatch.setattr(
        service_units.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=2, stdout="", stderr="x" * 350,
        ),
    )

    with pytest.raises(service_units.JournalctlUnavailable) as raised:
        service_units.run_journalctl_json(
            ("a",), since="now", until="now", output_fields=("MESSAGE",),
        )

    assert raised.value.returncode == 2
    assert str(raised.value) == "x" * 300


def test_run_journalctl_json_wraps_process_failure_without_a_returncode(monkeypatch):
    def fail(*_a, **_k):
        raise subprocess.TimeoutExpired("journalctl", 20)

    monkeypatch.setattr(service_units.subprocess, "run", fail)

    with pytest.raises(service_units.JournalctlUnavailable) as raised:
        service_units.run_journalctl_json(
            ("a",), since="now", until="now", output_fields=("MESSAGE",),
        )

    assert raised.value.returncode is None


def _record(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(argv[1:])
        return SimpleNamespace(returncode=5 if argv[1] == "reset-failed" else 0)

    monkeypatch.setattr(service_units.subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize(
    ("change", "kwargs", "expected"),
    [
        (service_units.restart_for_change, {},
         [["reset-failed", "a.service", "b.service"], ["restart", "a.service", "b.service"]]),
        (service_units.start_for_change, {"no_block": True},
         [["reset-failed", "a.service", "b.service"], ["--no-block", "start", "a.service", "b.service"]]),
        (service_units.stop_for_change, {},
         [["stop", "a.service", "b.service"], ["reset-failed", "a.service", "b.service"]]),
    ],
    ids=["restart", "start", "stop"],
)
def test_a_change_brackets_its_verb_with_reset_failed(monkeypatch, change, kwargs, expected):
    """Reset before a start (a start-limited unit comes back); reset after a
    blocking stop (the unit is left inactive, so the recovery sweep leaves it
    off). The verb's exit code is the answer; a refused reset is not."""
    calls = _record(monkeypatch)

    assert change("a.service", "b.service", **kwargs) == 0
    assert calls == expected


@pytest.mark.parametrize(
    "change",
    [service_units.restart_for_change, service_units.start_for_change, service_units.stop_for_change],
)
def test_a_change_never_emits_a_bare_reset_failed(monkeypatch, change):
    """A bare `reset-failed` clears every failed state on the box, fan-in's and
    outputd's start counts included (ADR-0409)."""
    calls = _record(monkeypatch)

    change("a.service")
    assert ["reset-failed"] not in calls
    assert all(call[-1] == "a.service" for call in calls)


@pytest.mark.parametrize(
    ("error", "rc"),
    [(FileNotFoundError("systemctl"), 127), (subprocess.TimeoutExpired("systemctl", 1), 124)],
)
def test_a_change_reports_a_missing_or_hung_systemctl_as_an_exit_code(monkeypatch, error, rc):
    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(service_units.subprocess, "run", fail)
    assert service_units.restart_for_change("a.service") == rc
