# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Active-speaker preset loading."""

from __future__ import annotations

import json
from pathlib import Path

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError, ActiveSpeakerPreset


def load_active_speaker_preset(preset_path: Path) -> ActiveSpeakerPreset:
    try:
        raw = json.loads(preset_path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ActiveSpeakerConfigError(f"could not read active preset: {e}") from e
    except json.JSONDecodeError as e:
        raise ActiveSpeakerConfigError(f"active preset is not valid JSON: {e}") from e
    return ActiveSpeakerPreset.from_mapping(raw)
