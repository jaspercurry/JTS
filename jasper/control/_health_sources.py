# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The music-source label and unit tables shared across the audio-health
leaves (see ``_health_fields`` for why this is a leaf).
"""
from __future__ import annotations

from ..local_sources.registry import local_source_lifecycles
from jasper.local_sources.music_sources import MUSIC_SOURCE_SPECS
from ._health_fields import DIAGNOSTICS_REMEDY, RESTART_REMEDY

SOURCE_LABELS = {
    spec.id.value: spec.display_name for spec in MUSIC_SOURCE_SPECS
}
SOURCE_HEALTH_UNITS = {
    lifecycle.source.value: lifecycle.runtime_units
    for lifecycle in local_source_lifecycles()
}
SOURCE_OFF_DRIFT_UNITS = {
    lifecycle.source.value: lifecycle.park_units
    for lifecycle in local_source_lifecycles()
}

# The household sentence for a source whose renderer has failed. Which unit
# failed and how belongs to doctor's per-renderer checks.
SOURCE_UNAVAILABLE_DETAIL = (
    f"JTS could not start this source. {RESTART_REMEDY} {DIAGNOSTICS_REMEDY}"
)

# For a source still running after the household turned it Off. Saving the
# choice again re-runs the reconciler that stops it.
SOURCE_OFF_DRIFT_DETAIL = (
    "It is still running even though Playback sources has it turned off. Set it "
    "to Off again in Playback sources to clear this."
)
