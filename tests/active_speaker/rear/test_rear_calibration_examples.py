# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pin that the published example document still validates."""
from __future__ import annotations

import json
from pathlib import Path

from jasper.active_speaker.graph.rear_stage import read_rear_calibration

ROOT = Path(__file__).resolve().parents[3] / "docs" / "examples"


def test_rear_example_document_validates():
    raw = json.loads((ROOT / "rear_calibration_electrical_example.json").read_text(encoding="utf-8"))
    assert read_rear_calibration(raw, sample_rate=raw["sample_rate_hz"]) == raw
