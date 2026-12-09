# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

from tests.systemd_unit_helpers import assignments_for


ROOT = Path(__file__).resolve().parents[1]


def test_peering_env_file_is_sourced_by_voice_and_control_units():
    """Both jasper-voice and jasper-control must source peering.env.
    """
    voice_unit = (ROOT / "deploy" / "systemd" / "jasper-voice.service").read_text()
    control_unit = (ROOT / "deploy" / "systemd" / "jasper-control.service").read_text()
    assert "-/var/lib/jasper/peering.env" in assignments_for(
        voice_unit, "EnvironmentFile"
    )
    assert "-/var/lib/jasper/peering.env" in assignments_for(
        control_unit, "EnvironmentFile"
    )
