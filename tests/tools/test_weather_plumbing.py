# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

from tests.systemd_unit_helpers import assignments_for

ROOT = Path(__file__).resolve().parents[2]


def test_weather_env_file_is_sourced_by_voice_unit():
    voice_unit = (ROOT / "deploy" / "systemd" / "jasper-voice.service").read_text()
    assert "-/var/lib/jasper/weather.env" in assignments_for(
        voice_unit, "EnvironmentFile"
    )
