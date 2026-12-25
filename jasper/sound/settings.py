# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Global sound-output settings (distinct from per-profile EQ).

Every preference profile shares this output gain stage:

- ``headroom_trim_db``: fixed digital attenuation for clip safety when JTS runs
  at full digital volume into an external amp. ``0`` by default, so boosts
  apply at unity.
- ``match_loudness``: turns each profile down by its loudness-weighted gain, so
  switching profiles compares tone, not volume.
- ``volume_floor_db``: the floor of the global 1..100% speaker-volume curve. 0%
  is a true mute; 1% sits strictly above this floor.

``/var/lib/jasper/sound_settings.json`` is wizard-owned (``/sound/eq/`` and
``/sound/output/``). An absent or corrupt file gives the "change nothing"
defaults, so it can never silently alter the sound.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jasper.platform.atomic_io import CONFIG_FILE_MODE, atomic_write_json
from jasper.camilla.volume_floor import (
    DEFAULT_VOLUME_FLOOR_DB,
    VOLUME_FLOOR_MAX_DB,
    VOLUME_FLOOR_MIN_DB,
    normalize_volume_floor_db,
)
from jasper.platform.biquad import FilterSpec
from .profile import (
    SoundProfile,
    _coerce_bool,
    _coerce_float,
    build_sound_filter_slots,
    load_profile,
    loudness_compensation_db,
)
from jasper.platform.paths import resolve_state_path

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_VOLUME_FLOOR_DB",
    "HEADROOM_TRIM_MAX_DB",
    "SoundSettings",
    "VOLUME_FLOOR_MAX_DB",
    "VOLUME_FLOOR_MIN_DB",
    "load_sound_settings",
    "output_trim_db",
    "resolve_settings_path",
    "save_sound_settings",
]

SETTINGS_PATH = "/var/lib/jasper/sound_settings.json"

# More than 12 dB of global attenuation is volume control, not headroom.
HEADROOM_TRIM_MAX_DB = 12.0


@dataclass(frozen=True)
class SoundSettings:
    headroom_trim_db: float = 0.0
    match_loudness: bool = False
    volume_floor_db: float = DEFAULT_VOLUME_FLOOR_DB

    @classmethod
    def from_mapping(cls, raw: Any) -> "SoundSettings":
        raw = raw if isinstance(raw, dict) else {}
        trim = _coerce_float(raw.get("headroom_trim_db"), 0.0)
        trim = min(HEADROOM_TRIM_MAX_DB, max(0.0, trim))
        return cls(
            headroom_trim_db=round(trim, 3),
            match_loudness=_coerce_bool(raw.get("match_loudness"), False),
            volume_floor_db=normalize_volume_floor_db(
                raw.get("volume_floor_db", DEFAULT_VOLUME_FLOOR_DB)
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "headroom_trim_db": round(self.headroom_trim_db, 3),
            "match_loudness": self.match_loudness,
            "volume_floor_db": round(self.volume_floor_db, 3),
        }


def resolve_settings_path(path: str | Path | None) -> Path:
    return resolve_state_path(path, "JASPER_SOUND_SETTINGS_PATH", SETTINGS_PATH)


def load_sound_settings(path: str | Path | None = None) -> SoundSettings:
    settings_path = resolve_settings_path(path)
    try:
        return SoundSettings.from_mapping(json.loads(settings_path.read_text()))
    except FileNotFoundError:
        return SoundSettings()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning("could not read sound settings %s: %s", settings_path, e)
        return SoundSettings()


def save_sound_settings(
    settings: SoundSettings, path: str | Path | None = None
) -> None:
    settings_path = resolve_settings_path(path)
    # 0640 group jasper: the non-root jasper-control and jasper-voice read the
    # volume floor (not a secret).
    atomic_write_json(settings_path, settings.to_dict(), mode=CONFIG_FILE_MODE)


def output_trim_db(profile: SoundProfile, settings: SoundSettings) -> float:
    """Combine manual output attenuation with the saved loudness compensation."""
    trim = settings.headroom_trim_db
    if settings.match_loudness:
        trim += loudness_compensation_db(profile)
    return round(trim, 3)


def saved_sound_layers() -> tuple[tuple[FilterSpec, ...], float]:
    profile = load_profile()
    return build_sound_filter_slots(profile), output_trim_db(profile, load_sound_settings())
