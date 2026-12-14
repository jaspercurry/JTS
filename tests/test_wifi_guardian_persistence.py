# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
from pathlib import Path

import pytest

from jasper.net.wifi_guardian_persistence import (
    DEFAULT_PATH,
    WifiStash,
    active_wifi_connection,
    clear_stash,
    read_stash,
    write_stash,
)


def _path(tmp_path: Path) -> Path:
    return tmp_path / "wifi_guardian.env"


def test_default_path_constant():
    assert DEFAULT_PATH == "/var/lib/jasper-secrets/wifi_guardian.env"


def test_read_missing_returns_none(tmp_path):
    assert read_stash(_path(tmp_path)) is None


@pytest.mark.parametrize(
    ("ssid", "psk", "key_mgmt"),
    [
        ("MyNetwork", "correcthorsebatterystaple", "wpa-psk"),
        ("GuestWifi", "", "none"),
        # Spaces are legal in a WPA PSK; trimming would lock the user out.
        ("MyNet", "correct horse battery staple", "wpa-psk"),
        ("New", "newpsk2", "sae"),
    ],
)
def test_round_trip(tmp_path, ssid, psk, key_mgmt):
    p = _path(tmp_path)
    write_stash(p, "Old", "oldpsk1", "wpa-psk")
    write_stash(p, ssid, psk, key_mgmt)
    assert read_stash(p) == WifiStash(ssid=ssid, psk=psk, key_mgmt=key_mgmt)


def test_written_file_mode_is_0600(tmp_path):
    """PSK is in the file — must be root-only, even after a careless
    chmod on /var/lib/jasper."""
    p = _path(tmp_path)
    write_stash(p, "X", "y", "wpa-psk")
    mode = os.stat(p).st_mode & 0o777
    assert mode == 0o600


@pytest.mark.parametrize(
    ("ssid", "key_mgmt", "match"),
    [("", "wpa-psk", "ssid"), ("EAP-Net", "wpa-eap", "enterprise")],
    ids=["empty_ssid", "enterprise"],
)
def test_write_refuses_a_stash_the_guardian_cannot_use(tmp_path, ssid, key_mgmt, match):
    with pytest.raises(ValueError, match=match):
        write_stash(_path(tmp_path), ssid, "secret", key_mgmt)
    assert not _path(tmp_path).exists()


@pytest.mark.parametrize(
    "text",
    [
        "JASPER_WIFI_SSID=EnterpriseNet\nJASPER_WIFI_PSK=secret\nJASPER_WIFI_KEY_MGMT=wpa-eap\n",
        "JASPER_WIFI_PSK=secret\nJASPER_WIFI_KEY_MGMT=wpa-psk\n",
        "JASPER_WIFI_SSID=\nJASPER_WIFI_PSK=p\n",
    ],
    ids=["enterprise", "missing_ssid", "empty_ssid"],
)
def test_read_rejects_an_unusable_stash(tmp_path, text):
    p = _path(tmp_path)
    p.write_text(text)
    assert read_stash(p) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "JASPER_WIFI_SSID=X\nJASPER_WIFI_PSK=\n",
            WifiStash(ssid="X", psk="", key_mgmt="none"),
            id="key_mgmt_defaults_to_none",
        ),
        pytest.param(
            "# seeded by install.sh\nOTHER_KEY=99\nJASPER_WIFI_SSID=Home\n"
            "JASPER_WIFI_PSK=secret\nJASPER_WIFI_KEY_MGMT=wpa-psk\n",
            WifiStash(ssid="Home", psk="secret", key_mgmt="wpa-psk"),
            id="ignores_comments_and_other_keys",
        ),
        # nmcli quotes values with whitespace; one matching layer is stripped.
        pytest.param(
            'JASPER_WIFI_SSID="My Home Wifi"\nJASPER_WIFI_PSK="correct horse"\n'
            'JASPER_WIFI_KEY_MGMT="wpa-psk"\n',
            WifiStash(ssid="My Home Wifi", psk="correct horse", key_mgmt="wpa-psk"),
            id="quoted_values",
        ),
    ],
)
def test_read_parses_hand_written_stash(tmp_path, text, expected):
    p = _path(tmp_path)
    p.write_text(text)
    assert read_stash(p) == expected


def test_clear_stash_is_rm_f(tmp_path):
    p = _path(tmp_path)
    write_stash(p, "X", "y", "wpa-psk")
    assert p.exists()
    clear_stash(p)
    assert not p.exists()
    clear_stash(p)


def test_write_creates_parent_directory(tmp_path):
    """Match mic_mute_persistence's contract: nested paths Just Work."""
    p = tmp_path / "nested" / "deeper" / "wifi_guardian.env"
    write_stash(p, "X", "y", "wpa-psk")
    assert read_stash(p) is not None


def test_psk_never_appears_in_log_records(tmp_path, caplog):
    """The whole point of the redaction discipline. Write, read,
    re-write, clear — none of these should leak the PSK to logs."""
    p = _path(tmp_path)
    psk = "super-secret-psk-do-not-log-32xq"
    with caplog.at_level("DEBUG"):
        write_stash(p, "X", psk, "wpa-psk")
        read_stash(p)
        write_stash(p, "X", psk + "-changed", "wpa-psk")
        clear_stash(p)
    for record in caplog.records:
        assert psk not in record.getMessage()
        assert psk not in str(record.args or ())


def test_write_failure_is_raised_for_callers_to_handle(tmp_path, monkeypatch):
    """Unlike mic_mute_persistence (which swallows), this module's
    write_stash raises so the wizard's hook can log a warning AND
    surface the drift via doctor."""
    import jasper.platform.atomic_io as atomic_io_mod

    def boom(*args, **kwargs):
        raise OSError("simulated permission denied")

    monkeypatch.setattr(atomic_io_mod.tempfile, "mkstemp", boom)
    with pytest.raises(OSError, match="simulated"):
        write_stash(_path(tmp_path), "X", "y", "wpa-psk")


@pytest.mark.parametrize(
    "row,expected_name",
    [
        ("802-11-wireless:wlan0:HomeWiFi", "HomeWiFi"),
        # nmcli -t escapes a literal colon in the variable-content NAME field;
        # a NAME-first field order mis-parses the escape as a separator.
        (r"802-11-wireless:wlan0:Home\:2.4G", "Home:2.4G"),
        ("wifi:wlan0:AT&T:5G", "AT&T:5G"),
        ("802-3-ethernet:eth0:Wired connection 1", None),
    ],
)
def test_active_wifi_connection_parses_the_wifi_row(row, expected_name):
    name, device = active_wifi_connection(row + "\n")

    assert name == expected_name
    assert device == ("wlan0" if expected_name else None)
