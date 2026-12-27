# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import stat
from pathlib import Path

from jasper.platform.atomic_io import write_env_file
from jasper.web import _common
from tests.install_surface import JASPER_GROUP_STUBS
from tests.shell_runner import run_bash

ROOT = Path(__file__).resolve().parents[2]


def test_secret_env_mode_is_group_readable_0640():
    assert _common.SECRET_ENV_MODE == 0o640, (
        "cross-daemon secret env files must be 0640; the owning group is set "
        "by the broad state dir or the secret compartment."
    )


def test_write_env_file_secret_mode_is_group_readable(tmp_path):
    """Behavioural: a file written with SECRET_ENV_MODE is group-readable."""
    p = tmp_path / "secret.env"
    write_env_file(str(p), {"K": "v"}, mode=_common.SECRET_ENV_MODE, owner="a test")
    mode = stat.S_IMODE(os.stat(p).st_mode)
    assert mode == 0o640, f"expected 0640, got {oct(mode)}"
    assert mode & stat.S_IRGRP, "group must be able to read the secret env file"
    assert not (mode & (stat.S_IROTH | stat.S_IWOTH)), "world must have no access"


# Each secret wizard must WRITE its creds file with SECRET_ENV_MODE (forward
# fix), so a save doesn't revert it to the 0600 default and re-break the drop.
SECRET_WIZARDS = {
    "jasper/web/voice_setup.py": "voice_provider.env",
    "jasper/web/spotify_setup.py": "spotify_credentials.env",
    "jasper/web/google_setup.py": "google_credentials.env",
    "jasper/web/transit_setup.py": "google_routes.env",
    "jasper/web/home_assistant_setup.py": "home_assistant.env",
}


def test_secret_wizards_use_secret_env_mode():
    for rel, fname in SECRET_WIZARDS.items():
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "SECRET_ENV_MODE" in src, (
            f"{rel} must write {fname} with SECRET_ENV_MODE (0640 group-readable)"
        )
        # No secret wizard should still pass mode=0o600 to write_env_file.
        assert "mode=0o600" not in src, (
            f"{rel} still writes a secret env file at 0o600 — widen to "
            "SECRET_ENV_MODE so the non-root jasper-control can read it."
        )


def test_install_widens_secret_env_on_upgrade():
    """Secrets (ADR-0351): the one step that opens files to group `jasper` names what
    jasper-control reads from disk, and no file of a secret compartment."""
    proc = run_bash(["-c", f"""
set -euo pipefail
{JASPER_GROUP_STUBS}
/usr/bin/python3() {{ shift 2; printf '%s\\n' "$@"; }}
source {ROOT}/deploy/lib/install/state-and-secrets.sh
STATE_DIR=/var/lib/jasper ENV_DIR=/etc/jasper CAMILLA_CONFIGS_DIR=/nonexistent
SECRETS_DIR=/var/lib/jasper-secrets INTSECRETS_DIR=/var/lib/jasper-intsecrets
heal_shared_state_modes
"""], timeout=30)
    assert proc.returncode == 0, proc.stderr
    modes = {
        path: mode
        for _kind, mode, path in (row.split(":", 2) for row in proc.stdout.splitlines())
    }
    for path in (
        "/etc/jasper/jasper.env",
        "/var/lib/jasper/voice_provider.env",
        "/var/lib/jasper/household_secret",
        "/var/lib/jasper/sound_profile.json",
        "/var/lib/jasper/sound_settings.json",
        "/var/lib/jasper/transit.env",
        "/var/lib/jasper/weather.env",
    ):
        assert modes.get(path) == "0640", path
    assert modes.get("/var/lib/jasper/.wake_model.env.lock") == "0660"
    # jasper-control derives the SSID without the Wi-Fi password.
    assert not {Path(path).name for path in modes} & {
        "wifi_guardian.env", "google_credentials.env", "google_routes.env",
        "spotify_credentials.env", "home_assistant.env",
    }
    assert not [
        path for path in modes
        if path.startswith(("/var/lib/jasper-secrets", "/var/lib/jasper-intsecrets"))
    ]
