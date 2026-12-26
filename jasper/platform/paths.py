# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared paths and state-file resolution."""
from __future__ import annotations

import os
from pathlib import Path


AEC_ALIGNMENT_RECORD_PATH = "/run/jasper-aec-init/alignment"
# deploy/bin/jasper-aec-reconcile and jasper/cli/doctor/aec.py spell the same path.
AEC_COMMISSION_MARKER_PATH = "/run/jasper-chip-aec-commission/active"
CANONICAL_CAMILLA_CONFIG_DIR = Path("/var/lib/camilladsp/configs")
# camilla#1 (outputd) and camilla#2 (crossover); the units' --statefile flags
# in deploy/systemd/ spell the same paths.
DEFAULT_CAMILLA_STATEFILE = Path("/var/lib/camilladsp/outputd-statefile.yml")
DEFAULT_CAMILLA2_STATEFILE = Path("/var/lib/camilladsp/crossover-statefile.yml")
I2S_HAT_REBOOT_REQUIRED_PATH = "/run/jasper-output-hardware/i2s-hat-reboot-required"
MIC_PROFILE_STATE_PATH = "/run/jasper-mic-profile/xvf3800.json"
OUTPUT_HARDWARE_STATE_PATH = "/run/jasper-output-hardware/output_hardware.json"
OUTPUT_TOPOLOGY_PATH = "/var/lib/jasper/output_topology.json"
SOUNDS_DIR = "/var/lib/jasper/sounds"
VOICE_PROVIDER_IDS_FILE = "/var/lib/jasper/voice_provider_ids"
WAKE_EVENTS_DIR = "/var/lib/jasper/wake-events"
XVF_FIRMWARE_UPDATE_STATE_PATH = "/var/lib/jasper/xvf-firmware-update.json"


def resolve_state_path(
    explicit: str | os.PathLike[str] | None,
    env_name: str | None,
    default: str | os.PathLike[str],
) -> Path:
    """``explicit``, else ``$env_name``, else ``default``. The environment is read
    at call time: a long-lived daemon must see a later change."""
    env_value = os.environ.get(env_name) if env_name else None
    return Path(explicit or env_value or default)


def camilla_statefile(path: str | os.PathLike[str] | None = None) -> Path:
    return resolve_state_path(path, "JASPER_CAMILLA_STATEFILE", DEFAULT_CAMILLA_STATEFILE)


def crossover_statefile(path: str | os.PathLike[str] | None = None) -> Path:
    return resolve_state_path(path, "JASPER_CAMILLA2_STATEFILE", DEFAULT_CAMILLA2_STATEFILE)
