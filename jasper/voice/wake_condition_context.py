# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runtime acoustic-condition label (music, quiet, ambient) for wake telemetry.

Music wins first: it is the main false-fire driver and the most reliable signal.
The wake fire gate never reads the label.
"""
from __future__ import annotations

from dataclasses import dataclass

# Playback-chain loudness (dBFS) above which we call it music. Also used by
# jasper.voice.content_activity.
MUSIC_FLOOR_DBFS: float = -60.0

# Mic-capture noise floor (dBFS) above which a non-music room counts as
# "ambient" rather than "quiet". PLACEHOLDER — tune against the corpus.
AMBIENT_FLOOR_DBFS: float = -50.0


@dataclass(frozen=True)
class ConditionContext:
    """``condition`` is one of
    :data:`jasper.voice.wake_conditions.CONDITIONS`."""

    condition: str
    music_active: bool
    music_dbfs: float | None
    noise_floor_dbfs: float | None


def classify_condition(
    music_dbfs: float | None,
    noise_floor_dbfs: float | None,
) -> ConditionContext:
    """A missing signal never raises: unknown music counts as not music, and an
    unknown noise floor as quiet.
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
