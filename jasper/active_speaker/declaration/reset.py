# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Clear active-speaker setup state after the output topology is reset. The generated CamillaDSP YAML files stay: they
are inert without the state JSON, and a loaded graph is reconciled separately.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from jasper.audio_measurement.geometry import rig as measurement_geometry
from jasper.platform.log_event import log_event

from .draft import _design_draft_path
from ..state_paths import baseline_profile_state_path

logger = logging.getLogger(__name__)

ACTIVE_SPEAKER_SETUP_RESET_KIND = "jts_active_speaker_setup_reset"


def active_speaker_setup_state_paths() -> dict[str, Path]:
    return {
        "design_draft": _design_draft_path(),
        "baseline_profile": baseline_profile_state_path(),
        "measurement_geometry": Path(measurement_geometry.DEFAULT_PATH),
    }


def clear_active_speaker_setup_state() -> dict[str, Any]:
    cleared: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for artifact_id, path in active_speaker_setup_state_paths().items():
        try:
            path.unlink()
        except FileNotFoundError:
            missing.append({"id": artifact_id, "path": str(path)})
        except OSError as exc:
            errors.append({
                "id": artifact_id,
                "path": str(path),
                "error": f"{type(exc).__name__}: {exc}",
            })
        else:
            cleared.append({"id": artifact_id, "path": str(path)})

    status = "partial" if errors else "cleared"
    log_event(
        logger,
        "active_speaker.setup_reset",
        status=status,
        cleared=len(cleared),
        missing=len(missing),
        errors=len(errors),
        level=logging.WARNING if errors else logging.INFO,
    )
    return {
        "artifact_schema_version": 1,
        "kind": ACTIVE_SPEAKER_SETUP_RESET_KIND,
        "status": status,
        "cleared": cleared,
        "missing": missing,
        "errors": errors,
    }


__all__ = [
    "ACTIVE_SPEAKER_SETUP_RESET_KIND",
    "active_speaker_setup_state_paths",
    "clear_active_speaker_setup_state",
]
