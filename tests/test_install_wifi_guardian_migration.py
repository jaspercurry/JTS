# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Test the install.sh `migrate_wifi_guardian` shell helper.

The helper seeds /var/lib/jasper-secrets/wifi_guardian.env from the currently-
active NM WiFi profile during install, covering the SSH-driven setup
case where the operator brought up WiFi via raspi-config or `nmcli`
directly before ever opening the /wifi/ wizard.

We exercise it by extracting the helper from its installer lib
(deploy/lib/install/state-and-secrets.sh) under bash with a fake nmcli on
PATH and JTS env vars (SECRETS_DIR, etc.) pointing at tmp_path.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_LIB = ROOT / "deploy" / "lib" / "install" / "state-and-secrets.sh"


def _write_fake_nmcli(
    bin_dir: Path,
    *,
    active: str,
    secrets: str,
    secrets_name: str = "",
) -> None:
    """Write a fake nmcli that responds to the two queries the
    migration helper makes.

    `active`: response for `nmcli -t -f TYPE,NAME connection show --active`
    `secrets`: response for `nmcli -s -t -f 802-11-... connection show NAME`
    `secrets_name`: when non-empty, the secrets response is withheld unless
    nmcli's `connection show` NAME argument (its last positional arg)
    equals this exactly — proves the caller unescaped the active profile
    name before using it as an nmcli argument.
    """
    fake = bin_dir / "nmcli"
    fake.write_text(rf"""#!/bin/bash
# Detect whether `--active` is in argv.
active_flag=0
for a in "$@"; do
    [[ "$a" == "--active" ]] && active_flag=1
done
if [[ "$active_flag" == "1" ]]; then
    cat <<'NMCLI_ACTIVE'
{active}
NMCLI_ACTIVE
    exit 0
fi

# Show-secrets variant for `connection show <NAME>`. NAME is nmcli's last
# positional argument.
secrets_flag=0
for a in "$@"; do
    [[ "$a" == "-s" ]] && secrets_flag=1
done
if [[ "$secrets_flag" == "1" ]]; then
    if [[ -n "{secrets_name}" && "${{!#}}" != "{secrets_name}" ]]; then
        exit 0
    fi
    cat <<'NMCLI_SECRETS'
{secrets}
NMCLI_SECRETS
    exit 0
fi
exit 0
""")
    fake.chmod(0o755)


def _run_migrate(
    tmp_path: Path,
    *,
    active: str = "",
    secrets: str = "",
    secrets_name: str = "",
    pre_stash: str | None = None,
    with_nmcli: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Extract + run migrate_wifi_guardian against tmp_path."""
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    if pre_stash is not None:
        (secrets_dir / "wifi_guardian.env").write_text(pre_stash)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("awk", "cat", "chmod", "mktemp", "mv"):
        target = shutil.which(name)
        assert target is not None, f"{name} is required for this test"
        (bin_dir / name).symlink_to(target)
    if with_nmcli:
        _write_fake_nmcli(bin_dir, active=active, secrets=secrets, secrets_name=secrets_name)

    # Build a shell wrapper that sources only the helper definitions
    # (NOT the full install run — install.sh isn't designed to be
    # sourced in isolation since it has side-effecting top-level
    # statements). We extract the function body via sed.
    helper = subprocess.run(
        ["bash", "-c",
         rf"sed -n '/^migrate_wifi_guardian()/,/^}}/p' '{MIGRATIONS_LIB}'"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "migrate_wifi_guardian()" in helper, (
        "couldn't extract helper from state-and-secrets.sh — has the "
        "function been renamed or restructured?"
    )
    helper = "ensure_secrets_dir() { :; }\n" + helper

    # Run the helper with a hermetic PATH so a real Pi's /usr/bin/nmcli
    # cannot leak into the "nmcli missing" test case.
    path = str(bin_dir)
    env = {
        "PATH": path,
        "SECRETS_DIR": str(secrets_dir),
        "HOME": str(tmp_path),
    }
    return subprocess.run(
        ["/bin/bash", "-c", f"{helper}\nmigrate_wifi_guardian"],
        env=env, capture_output=True, text=True,
    )


def _stash_lines(tmp_path: Path) -> dict[str, str]:
    """Parse the resulting stash into a dict for assertions."""
    p = tmp_path / "secrets" / "wifi_guardian.env"
    if not p.exists():
        return {}
    out = {}
    for line in p.read_text().splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def test_migrate_wifi_guardian_seeds_from_active_profile(tmp_path):
    """The canonical SSH-driven setup case: operator ran `nmcli connect`
    via SSH; install.sh runs later and seeds the guardian stash from
    the live NM profile."""
    proc = _run_migrate(
        tmp_path,
        active="802-11-wireless:Home\n",
        secrets=(
            "802-11-wireless.ssid:Home\n"
            "802-11-wireless-security.psk:homepsk\n"
            "802-11-wireless-security.key-mgmt:wpa-psk\n"
        ),
    )
    assert proc.returncode == 0, proc.stderr
    fields = _stash_lines(tmp_path)
    assert fields["JASPER_WIFI_SSID"] == "Home"
    assert fields["JASPER_WIFI_PSK"] == "homepsk"
    assert fields["JASPER_WIFI_KEY_MGMT"] == "wpa-psk"


def test_migrate_wifi_guardian_seeded_file_is_mode_0600(tmp_path):
    """The stash contains the PSK — must be root-readable only."""
    _run_migrate(
        tmp_path,
        active="802-11-wireless:Home\n",
        secrets=(
            "802-11-wireless.ssid:Home\n"
            "802-11-wireless-security.psk:p\n"
            "802-11-wireless-security.key-mgmt:wpa-psk\n"
        ),
    )
    stash = tmp_path / "secrets" / "wifi_guardian.env"
    mode = os.stat(stash).st_mode & 0o777
    assert mode == 0o600


def test_migrate_wifi_guardian_idempotent_when_stash_exists(tmp_path):
    """Stash already exists → no-op. Don't overwrite operator's
    wizard-saved file just because nmcli has a different opinion."""
    pre = (
        "JASPER_WIFI_SSID=WizardNet\n"
        "JASPER_WIFI_PSK=wizardpsk\n"
        "JASPER_WIFI_KEY_MGMT=wpa-psk\n"
    )
    _run_migrate(
        tmp_path,
        active="802-11-wireless:DifferentNet\n",
        secrets=(
            "802-11-wireless.ssid:DifferentNet\n"
            "802-11-wireless-security.psk:differentpsk\n"
            "802-11-wireless-security.key-mgmt:wpa-psk\n"
        ),
        pre_stash=pre,
    )
    fields = _stash_lines(tmp_path)
    # Stash kept the wizard-saved values; the active profile is ignored.
    assert fields["JASPER_WIFI_SSID"] == "WizardNet"
    assert fields["JASPER_WIFI_PSK"] == "wizardpsk"


def test_migrate_wifi_guardian_noop_without_nmcli(tmp_path):
    """nmcli missing → no-op, no error. Ethernet-only / headless-CI hosts."""
    proc = _run_migrate(tmp_path, with_nmcli=False)
    assert proc.returncode == 0
    assert not (tmp_path / "secrets" / "wifi_guardian.env").exists()


def test_migrate_wifi_guardian_noop_without_active_wifi(tmp_path):
    """No active wifi connection → no-op (Ethernet-only Pi). Don't
    create an empty stash."""
    proc = _run_migrate(
        tmp_path,
        active="802-3-ethernet:eth0\n",
    )
    assert proc.returncode == 0
    assert not (tmp_path / "secrets" / "wifi_guardian.env").exists()


def test_migrate_wifi_guardian_skips_enterprise(tmp_path):
    """key_mgmt=wpa-eap → don't write a stash the guardian would
    refuse to act on."""
    proc = _run_migrate(
        tmp_path,
        active="802-11-wireless:EnterpriseNet\n",
        secrets=(
            "802-11-wireless.ssid:EnterpriseNet\n"
            "802-11-wireless-security.psk:\n"
            "802-11-wireless-security.key-mgmt:wpa-eap\n"
        ),
    )
    assert proc.returncode == 0
    assert not (tmp_path / "secrets" / "wifi_guardian.env").exists()


def test_migrate_wifi_guardian_unescapes_colon_in_profile_name(tmp_path):
    """nmcli terse output escapes a literal ':' in a field as '\\:'. A
    NAME containing one (e.g. "Kitchen:Office") must still be matched
    against TYPE and recovered verbatim — both for the stashed SSID and
    for the NAME argument passed to the second nmcli call, not silently
    no-op or leave the SSID with a stray backslash. `secrets_name`
    withholds the secrets response unless nmcli is asked to
    `connection show` the UNESCAPED name, so a still-escaped NAME
    fails this test rather than merely looking wrong in the stash."""
    proc = _run_migrate(
        tmp_path,
        active=r"802-11-wireless:Kitchen\:Office" + "\n",
        secrets=(
            r"802-11-wireless.ssid:Kitchen\:Office" + "\n"
            "802-11-wireless-security.psk:homepsk\n"
            "802-11-wireless-security.key-mgmt:wpa-psk\n"
        ),
        secrets_name="Kitchen:Office",
    )
    assert proc.returncode == 0, proc.stderr
    fields = _stash_lines(tmp_path)
    assert fields["JASPER_WIFI_SSID"] == "Kitchen:Office"
    assert fields["JASPER_WIFI_PSK"] == "homepsk"


def test_migrate_wifi_guardian_psk_not_in_stdout(tmp_path):
    """The success log line must not include the PSK — install.sh
    output streams to journalctl during deploy and ends up in the
    install transcript pasted into bug reports."""
    secret_psk = "ultra-secret-install-time-psk"
    proc = _run_migrate(
        tmp_path,
        active="802-11-wireless:Home\n",
        secrets=(
            f"802-11-wireless.ssid:Home\n"
            f"802-11-wireless-security.psk:{secret_psk}\n"
            f"802-11-wireless-security.key-mgmt:wpa-psk\n"
        ),
    )
    assert proc.returncode == 0
    # The PSK is in the file (mode 0600) but not in stdout/stderr.
    assert secret_psk not in proc.stdout
    assert secret_psk not in proc.stderr
    # The file does contain it.
    assert secret_psk in (tmp_path / "secrets" / "wifi_guardian.env").read_text()


@pytest.mark.parametrize("case", ["new_absent", "new_exists", "old_is_symlink"])
def test_move_wifi_guardian_stash_out_of_voice_state_dir(tmp_path, case):
    """An upgrade moves the voice-owned stash into the secrets compartment
    with its mode kept; the old path wins over a stale new-path stash; a
    symlink at the old path is never followed."""
    state_dir, secrets_dir = tmp_path / "state", tmp_path / "secrets"
    state_dir.mkdir()
    secrets_dir.mkdir()
    old, new = state_dir / "wifi_guardian.env", secrets_dir / "wifi_guardian.env"
    outside = tmp_path / "outside.env"
    if case == "old_is_symlink":
        outside.write_text("JASPER_WIFI_SSID=Outside\n")
        old.symlink_to(outside)
    else:
        old.write_text("JASPER_WIFI_SSID=Old\n")
        old.chmod(0o600)
    if case == "new_exists":
        new.write_text("JASPER_WIFI_SSID=New\n")
    helper = subprocess.run(
        ["sed", "-n", "/^move_wifi_guardian_stash()/,/^}/p", str(MIGRATIONS_LIB)],
        capture_output=True, text=True, check=True,
    ).stdout
    proc = subprocess.run(
        ["/bin/bash", "-c", f"{helper}\nmove_wifi_guardian_stash"],
        env={
            "PATH": "/usr/bin:/bin",
            "STATE_DIR": str(state_dir),
            "SECRETS_DIR": str(secrets_dir),
        },
        capture_output=True, text=True,
    )

    assert proc.returncode == 0, proc.stderr
    if case == "old_is_symlink":
        assert not new.exists() and not new.is_symlink()
        assert outside.read_text() == "JASPER_WIFI_SSID=Outside\n"
    else:
        assert not old.exists()
        assert _stash_lines(tmp_path)["JASPER_WIFI_SSID"] == "Old"
        assert os.stat(new).st_mode & 0o777 == 0o600
