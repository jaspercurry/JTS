# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The /system/ dashboard tones that only the page judges."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SYSTEM_JS = ROOT / "deploy" / "assets" / "system-status" / "js"
FORMAT_JS = SYSTEM_JS / "format.js"


def test_system_tone_helpers_judge_the_metrics_no_python_owner_judges() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")

    script = f"""
      import {{ readFileSync }} from "node:fs";
      const source = readFileSync({json.dumps(str(FORMAT_JS))}, "utf8");
      const mod = await import(
        "data:text/javascript;base64," + Buffer.from(source).toString("base64")
      );
      const out = {{
        loadOk: mod.loadPressureInfo(2.9, 4).tone,
        loadWarn: mod.loadPressureInfo(3.0, 4).tone,
        loadDanger: mod.loadPressureInfo(4.1, 4).tone,
        cpuWarn: mod.cpuUsageInfo([75, 75, 75, 75]).tone,
        cpuDanger: mod.cpuUsageInfo([95, 95, 95, 95]).tone,
        tempWarn: mod.temperatureInfo(75, 0, 0).tone,
        tempDanger: mod.temperatureInfo(80, 0, 0).tone,
        tempMissing: mod.temperatureDisplay(null, 0, 0),
        tempZero: mod.temperatureDisplay(0, 0, 0),
        psiAbsent: mod.memoryPressureInfo(null, null),
      }};
      console.log(JSON.stringify(out));
    """
    result = subprocess.run(
        [node, "--input-type=module"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)

    assert out["loadOk"] == "ok"
    assert out["loadWarn"] == "warn"
    assert out["loadDanger"] == "danger"
    assert out["cpuWarn"] == "warn"
    assert out["cpuDanger"] == "danger"
    assert out["tempWarn"] == "warn"
    assert out["tempDanger"] == "danger"
    assert out["tempMissing"] == {
        "value": "Unavailable",
        "sub": "Thermal sensor unavailable",
        "tone": "idle",
        "chartable": False,
    }
    assert out["tempZero"] == {
        "value": "32°F",
        "sub": "0.0°C",
        "tone": "ok",
        "chartable": True,
    }
    # No PSI on this kernel must read as "no reading", never as a calm zero.
    assert out["psiAbsent"]["value"] == "no PSI"
    assert out["psiAbsent"]["killed"] is False
