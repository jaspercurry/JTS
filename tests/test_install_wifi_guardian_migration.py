# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The Wi-Fi step of the install, against a fake `nmcli`."""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

import pytest

from jasper.net.wifi_guardian_persistence import WifiStash, read_stash, write_stash
from tests.install_surface import INSTALL_LIB_DIR, REPO
from tests.shell_runner import run_bash

_PSK = r"blue:horse\42"
_HOME = WifiStash("Home:2.4G", _PSK, "wpa-psk")
_WIZARD = WifiStash("WizardNet", "wizardpsk", "sae")
_HARDEN = [
    "connection modify Home:2.4G connection.autoconnect yes "
    "connection.autoconnect-retries 0 802-11-wireless.powersave 2 "
    "ipv6.method link-local",
    "device reapply wlan0",
]


@pytest.mark.parametrize(
    ("active", "key_mgmt", "before", "changes", "after"),
    [
        (r"802-11-wireless:wlan0:Home\:2.4G", "wpa-psk", None, _HARDEN, _HOME),
        (r"802-11-wireless:wlan0:Home\:2.4G", "wpa-psk", _WIZARD, _HARDEN, _WIZARD),
        # The guardian cannot recreate an enterprise network.
        (r"802-11-wireless:wlan0:Home\:2.4G", "wpa-eap", None, _HARDEN, None),
        ("802-3-ethernet:eth0:Wired", "", None, [], None),
        # No nmcli at all.
        (None, "", None, [], None),
    ],
    ids=["seeds", "keeps_the_saved_stash", "enterprise", "wired", "no_nmcli"],
)
def test_the_install_hardens_and_stashes_the_active_wifi(
    tmp_path: Path, active, key_mgmt, before, changes, after
):
    stash = tmp_path / "wifi_guardian.env"
    if before is not None:
        write_stash(stash, before.ssid, before.psk, before.key_mgmt)
    python = tmp_path / "opt/.venv/bin/python"
    python.parent.mkdir(parents=True)
    # nmcli is found on this PATH only.
    python.write_text(
        f'#!/bin/sh\nPATH={shlex.quote(str(tmp_path / "bin"))}:/nonexistent '
        f'PYTHONPATH={shlex.quote(str(REPO))} exec {shlex.quote(sys.executable)} "$@"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    calls = tmp_path / "calls"
    if active is not None:
        nmcli = tmp_path / "bin/nmcli"
        nmcli.parent.mkdir()
        nmcli.write_text(
            f"""#!/bin/bash
case "$*" in
    *" --active") echo {shlex.quote(active)} ;;
    "-s "*"connection show Home:2.4G")
        # Unlike a row of a list, a single profile has no escapes.
        printf '%s\\n' '802-11-wireless.ssid:Home:2.4G' \\
            '802-11-wireless-security.psk:{_PSK}' \\
            '802-11-wireless-security.key-mgmt:{key_mgmt}' ;;
    *) echo "$*" >>{shlex.quote(str(calls))} ;;
esac
""",
            encoding="utf-8",
        )
        nmcli.chmod(0o755)

    result = run_bash(
        ["-c", f"set -euo pipefail; REPO_DIR={shlex.quote(str(REPO))}; "
         f"INSTALL_DIR={shlex.quote(str(tmp_path / 'opt'))}; "
         f"source {shlex.quote(str(INSTALL_LIB_DIR / 'state-and-secrets.sh'))}; "
         "adopt_active_wifi"],
        timeout=30,
        env={**os.environ, "JASPER_WIFI_STASH_FILE": str(stash)},
    )

    assert result.returncode == 0, result.stderr
    assert "WARN" not in result.stderr
    assert (calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []) == changes
    assert read_stash(stash) == after
    if after is not None:
        assert stash.stat().st_mode & 0o777 == 0o600
    assert "horse" not in result.stdout + result.stderr
