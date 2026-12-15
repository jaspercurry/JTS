# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runtime acoustic-condition label (music, quiet, ambient) for wake telemetry.

Music wins first: it is the main false-fire driver and the most reliable
signal. Quiet versus ambient comes from the pre-fire capture noise floor. The
label is recorded as ``wake_events.condition_class`` and the wake fire gate
never reads it. ``AMBIENT_FLOOR_DBFS`` is a placeholder still to be tuned
against the corpus.
"""
from __future__ import annotations

from dataclasses import dataclass

# Playback-chain loudness (dBFS) above which we call it music. The one
# threshold for "is music playing" — jasper.voice.content_activity also
# compares against this constant.
MUSIC_FLOOR_DBFS: float = -60.0

# Mic-capture noise floor (dBFS) above which a non-music room counts as
# "ambient" rather than "quiet". PLACEHOLDER — tune against the corpus.
AMBIENT_FLOOR_DBFS: float = -50.0


@dataclass(frozen=True)
class ConditionContext:
    """The acoustic situation at a wake fire.

    Recorded as ``wake_events.condition_class``. ``condition`` is always one of
    :data:`jasper.voice.wake_conditions.CONDITIONS`.
    """

    condition: str
    music_active: bool
    music_dbfs: float | None
    noise_floor_dbfs: float | None


def classify_condition(
    music_dbfs: float | None,
    noise_floor_dbfs: float | None,
) -> ConditionContext:
    """Map the two runtime signals to one acoustic condition. Pure.

    Music wins first. Otherwise the mic noise floor splits ambient
    (AC/fridge/TV murmur) from quiet. A missing signal degrades toward the
    *quieter* classification (never raises): unknown music -> not music;
    unknown noise floor -> quiet. So a misread can only make wake less eager,
    never spuriously more.
    """
    music_active = music_dbfs is not None and music_dbfs > MUSIC_FLOOR_DBFS
    if music_active:
        condition = "music"
    elif noise_floor_dbfs is not None and noise_floor_dbfs > AMBIENT_FLOOR_DBFS:
        condition = "ambient"
    else:
        condition = "quiet"
    return ConditionContext(
        condition=condition,
        music_active=music_active,
        music_dbfs=music_dbfs,
        noise_floor_dbfs=noise_floor_dbfs,
    )
