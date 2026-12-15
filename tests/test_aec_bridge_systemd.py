# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Lock down jasper-aec-bridge.service's corpus env-file chain."""
from __future__ import annotations

import os
from pathlib import Path

from jasper.service_state import aec_ready
from tests.systemd_unit_helpers import (
    value_for as _value_for,
    values_for as _values_for,
)


REPO = Path(__file__).resolve().parents[1]
UNIT_PATH = REPO / "deploy" / "systemd" / "jasper-aec-bridge.service"
RECONCILER_PATH = REPO / "deploy" / "bin" / "jasper-aec-reconcile"
INSTALL_UNITS_PATH = REPO / "deploy" / "lib" / "install" / "systemd-units.sh"

def test_bridge_camilla_dependency_is_startup_only_not_lifecycle_coupled() -> None:
    """Regression guard for #1264."""
    unit = UNIT_PATH.read_text()
    assert "jasper-camilla.service" in _values_for(unit, "After")
    assert "jasper-camilla.service" in _values_for(unit, "Wants")
    assert "jasper-camilla.service" not in _values_for(unit, "Requires")
    assert "jasper-camilla.service" not in _values_for(unit, "PartOf")


def test_bridge_does_not_elect_process_wide_rt_to_avoid_rttime_startup_kill() -> None:
    """Regression guard for the 2026-06-27 jts finding: the G6 attempt elected a
    process-wide SCHED_FIFO policy plus a 200 ms RTTIME cap, but the bridge's
    CPU-heavy startup (a model load then ran >200 ms) hit the RTTIME
    hard limit while scheduled FIFO and was SIGKILLed (status=9/KILL) in a crash
    loop. jts3 has no XVF mic, so process-wide bridge RT was never exercised
    pre-merge."""
    unit = UNIT_PATH.read_text()
    assert _value_for(unit, "CPUSchedulingPolicy") is None, (
        "the AEC bridge must NOT set a process-wide RT policy — FIFO RTTIME-kills "
        "its model-loading startup (see the unit comment / 2026-06-27 jts finding)."
    )
    assert _value_for(unit, "CPUSchedulingPriority") is None
    assert _value_for(unit, "LimitRTTIME") is None
    # Pre-existing knobs stay (harmless with no policy elected); the softer
    # scheduling boosts the bridge always had remain.
    assert _value_for(unit, "LimitRTPRIO") == "99"
    assert _value_for(unit, "Nice") == "-10"


def test_bridge_sources_usb_mic_env_after_system_env() -> None:
    """The web UI writes USB-mic export intent under /var/lib/jasper
    because jasper-web cannot write /etc; the bridge sources it after
    /etc/jasper/jasper.env so the household choice wins.
    """
    unit = UNIT_PATH.read_text()
    env_files = [
        line.strip().split("=", 1)[1]
        for line in unit.splitlines()
        if line.strip().startswith("EnvironmentFile=")
    ]

    assert "-/etc/jasper/jasper.env" in env_files
    assert "-/var/lib/jasper/usb_mic.env" in env_files
    assert env_files.index("-/etc/jasper/jasper.env") < env_files.index(
        "-/var/lib/jasper/usb_mic.env"
    )


def test_bridge_gates_on_the_reconciler_published_ready_marker() -> None:
    """ADR-0224."""
    unit = UNIT_PATH.read_text()
    marker = aec_ready.DEFAULT_AEC_BRIDGE_READY_MARKER

    assert _values_for(unit, "ConditionPathExists") == (marker,)
    assert _value_for(unit, "ExecCondition") is None
    # An ordering edge here would deadlock: the reconciler blocking-restarts
    # this unit from inside its own ExecStart.
    assert "jasper-aec-reconcile.service" not in _values_for(unit, "After")
    assert f'AEC_BRIDGE_READY_MARKER="${{JASPER_AEC_BRIDGE_READY_MARKER:-{marker}}}"' in (
        RECONCILER_PATH.read_text()
    )
    # The streambox park is the one place outside the writer that removes it:
    # it disables the reconciler, so a leftover verdict would have nothing to
    # withdraw it before the next boot.
    assert f"rm -f {marker}" in INSTALL_UNITS_PATH.read_text()


def test_permanent_faults_park_without_spending_the_burst() -> None:
    """main() parks on EX_CONFIG and EX_NOINPUT; the unit treats both as a
    clean, unrestarted exit, so a mic absence stays silent (ADR-0340)."""
    unit = UNIT_PATH.read_text()
    for code in (os.EX_CONFIG, os.EX_NOINPUT):
        assert str(code) in _values_for(unit, "SuccessExitStatus")
        assert str(code) in _values_for(unit, "RestartPreventExitStatus")
