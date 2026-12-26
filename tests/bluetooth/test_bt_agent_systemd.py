# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Lock down bt-agent.service ownership."""
from __future__ import annotations

from pathlib import Path

from jasper.local_sources.markers import marker_path
from tests.systemd_unit_helpers import (
    assignments_for as _assignments_for,
    value_for as _value_for,
    values_for as _values_for,
)


REPO = Path(__file__).resolve().parents[2]
UNIT_PATH = REPO / "deploy" / "systemd" / "bt-agent.service"
BLUETOOTHD_DROP_IN = UNIT_PATH.parent / "bluetooth.service.d" / "jts-timeout.conf"


def test_bt_agent_uses_jts_no_code_agent() -> None:
    unit = UNIT_PATH.read_text()
    assert _assignments_for(unit, "ExecStart") == (
        "/opt/jasper/.venv/bin/jasper-bluetooth-agent",
    )


def test_bt_agent_has_short_stop_timeout() -> None:
    unit = UNIT_PATH.read_text()
    assert _value_for(unit, "TimeoutStopSec") == "10s"


def test_bt_agent_restarts_when_bluez_releases_it() -> None:
    unit = UNIT_PATH.read_text()
    assert _value_for(unit, "Restart") == "always"


def test_bt_agent_registers_again_with_each_new_bluetoothd() -> None:
    unit = UNIT_PATH.read_text()
    assert "bluetooth.service" in _values_for(unit, "BindsTo")
    assert "bluetooth.service" in _values_for(unit, "After")
    assert "bt-agent.service" in _values_for(BLUETOOTHD_DROP_IN.read_text(), "Wants")
    # The gate that keeps the agent off when a new bluetoothd pulls it in.
    assert _value_for(unit, "ConditionPathExists") == marker_path("bluetooth")


def test_bt_agent_carries_the_memory_bounds_its_siblings_do() -> None:
    """An unbounded optional daemon is what makes an OOM pick a critical one."""
    unit = UNIT_PATH.read_text()
    assert _value_for(unit, "MemoryHigh") == "60M"
    assert _value_for(unit, "MemoryMax") == "100M"
