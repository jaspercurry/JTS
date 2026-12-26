# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Default on-disk locations of the active-speaker state files and the baseline CamillaDSP config. It must stay a
leaf, so a caller that wants one path does not import the module that reads and writes the file.
"""

from __future__ import annotations

from pathlib import Path

from jasper.platform.json_fields import sha256_text
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR, resolve_state_path

BASELINE_PROFILE_STATE_ENV = "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE"
DEFAULT_BASELINE_PROFILE_STATE_PATH = Path(
    "/var/lib/jasper/active_speaker_baseline_profile.json"
)
BASELINE_CONFIG_PATH_ENV = "JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH"
DEFAULT_BASELINE_CONFIG_PATH = CANONICAL_CAMILLA_CONFIG_DIR / "active_speaker_baseline.yml"
AUDITION_STATE_ENV = "JASPER_ACTIVE_SPEAKER_AUDITION_STATE"
DEFAULT_AUDITION_STATE_PATH = Path("/run/jasper-active-speaker/audition.json")
#: The on-box campaign home: banked rounds, one directory each. A sibling of ``bundles.DEFAULT_SESSIONS_DIR``, so
#: session retention (``bundles.enforce_retention``) never walks over a banked round.
DEFAULT_CAMPAIGN_ROOT = Path("/var/lib/jasper/active_speaker/campaigns")


def baseline_profile_state_path(path: str | Path | None = None) -> Path:
    return resolve_state_path(
        path, BASELINE_PROFILE_STATE_ENV, DEFAULT_BASELINE_PROFILE_STATE_PATH
    )


def baseline_config_path(path: str | Path | None = None) -> Path:
    return resolve_state_path(path, BASELINE_CONFIG_PATH_ENV, DEFAULT_BASELINE_CONFIG_PATH)


def baseline_candidate_config_path(text: str, path: str | Path | None = None) -> Path:
    """The content-addressed sibling of :func:`baseline_config_path` a graph is applied from."""
    target = baseline_config_path(path)
    return target.with_name(f"{target.stem}_candidate_{sha256_text(text)[:12]}{target.suffix}")


def audition_state_path(path: str | Path | None = None) -> Path:
    return resolve_state_path(path, AUDITION_STATE_ENV, DEFAULT_AUDITION_STATE_PATH)
