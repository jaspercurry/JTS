# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.net import wifi

from pathlib import Path
from unittest.mock import patch

import pytest

from jasper.net import wifi_guardian_persistence
from tests._log_events import event_fields, event_records
from tests._nmcli_fakes import mock_proc as _mock_proc
from tests._nmcli_fakes import scripted_nmcli as _scripted_nmcli


def _stash_path(tmp_path: Path) -> Path:
    return tmp_path / "wifi_guardian.env"


def _saved_profile(ssid: str, psk: str = "", key_mgmt: str = ""):
    return _mock_proc(stdout=(
        f"802-11-wireless.ssid:{ssid}\n"
        f"802-11-wireless-security.psk:{psk}\n"
        f"802-11-wireless-security.key-mgmt:{key_mgmt}\n"
    ))


@pytest.fixture
def stash_path(tmp_path, monkeypatch):
    """Point the wizard's stash path at tmp_path. The wizard reads the
    env var at module-import time, so we have to monkeypatch the
    module-level constant directly too."""
    p = _stash_path(tmp_path)
    monkeypatch.setenv("JASPER_WIFI_STASH_FILE", str(p))
    monkeypatch.setattr(wifi, "_STASH_PATH", str(p))
    return p


# ====== connect_new hook ======


@pytest.mark.parametrize(
    ("ssid", "psk", "key_mgmt", "expected"),
    [
        pytest.param("Home", "myhomepsk", "wpa-psk", ("Home", "myhomepsk", "wpa-psk"), id="wpa_psk"),
        pytest.param("GuestNet", None, "", ("GuestNet", "", "none"), id="open_defaults_none"),
        # The guardian cannot recreate enterprise networks.
        pytest.param("EnterpriseNet", "ignored", "wpa-eap", None, id="enterprise_skipped"),
    ],
)
def test_connect_new_success_stashes_what_nm_saved(
    stash_path, caplog, ssid, psk, key_mgmt, expected,
):
    side_effect = _scripted_nmcli([
        _mock_proc(),  # _current_wifi: NAME,UUID,TYPE,DEVICE (empty)
        _mock_proc(),  # _profile_exists: NAME (empty)
        _mock_proc(returncode=0),  # the actual connect
        _mock_proc(),  # _current_wifi (empty: the SSID names the profile)
        _mock_proc(returncode=0),  # _harden_wifi_profile
        _saved_profile(ssid, psk or "", key_mgmt),  # _read_profile_secrets
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        with caplog.at_level("INFO"):
            ok, msg = wifi.connect_new(ssid, psk)

    assert ok is True
    assert ssid in msg
    if expected is None:
        assert not stash_path.exists()
        assert event_fields(caplog, "wifi_guardian.stash_skip")["reason"] == "enterprise"
    else:
        stash = wifi_guardian_persistence.read_stash(stash_path)
        assert stash is not None
        assert (stash.ssid, stash.psk, stash.key_mgmt) == expected


def test_connect_new_follows_the_profile_networkmanager_activated(stash_path):
    """NetworkManager can satisfy a new-network connect with a saved profile
    under another name (the OS imager's `netplan-wlan0-<SSID>`). The harden
    and the stash follow that profile, and the stash holds what it saved."""

    profile = "netplan-wlan0-HomeNet"
    hardened: list[str] = []

    def nmcli_side_effect(cmd, *args, **kwargs):
        if cmd[-2:] == ["show", "--active"]:
            return _mock_proc(stdout=f"{profile}:uuid-1:802-11-wireless:wlan0\n")
        if cmd[:3] == ["nmcli", "connection", "modify"]:
            hardened.append(cmd[3])
        if cmd[:2] == ["nmcli", "-s"] and cmd[-1] == profile:
            return _saved_profile("HomeNet", "saved-psk", "wpa-psk")
        return _mock_proc()

    with patch.object(wifi, "_run_nmcli", side_effect=nmcli_side_effect):
        ok, _ = wifi.connect_new("HomeNet", "typed-psk")

    assert ok is True
    assert hardened == [profile]
    stash = wifi_guardian_persistence.read_stash(stash_path)
    assert stash is not None
    assert (stash.ssid, stash.psk, stash.key_mgmt) == (
        "HomeNet", "saved-psk", "wpa-psk",
    )


def test_connect_new_success_hardens_nm_profile(stash_path, monkeypatch):
    """A successful wizard connect should persist NM settings that survive
    router flaps and keep `.local` mDNS fast for Apple clients."""

    calls: list[list[str]] = []

    def nmcli_side_effect(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return _mock_proc(returncode=0)

    with patch.object(wifi, "_run_nmcli", side_effect=nmcli_side_effect):
        ok, _ = wifi.connect_new("Home", "myhomepsk")

    assert ok is True
    assert [
        "nmcli", "connection", "modify", "Home",
        "connection.autoconnect", "yes",
        "connection.autoconnect-retries", "0",
        "802-11-wireless.powersave", "2",
        "ipv6.method", "link-local",
    ] in calls


def _hardening_fails(cmd, *args, **kwargs):
    if cmd[:3] == ["nmcli", "connection", "modify"]:
        return _mock_proc(returncode=1, stderr="Error: hardening failed")
    return _mock_proc(returncode=0)


def _hardening_raises(cmd, *args, **kwargs):
    if cmd[:3] == ["nmcli", "connection", "modify"]:
        raise FileNotFoundError("nmcli not found")
    return _mock_proc(returncode=0)


@pytest.mark.parametrize("nmcli", [_hardening_fails, _hardening_raises], ids=["nonzero", "oserror"])
@pytest.mark.parametrize(
    "connect",
    [lambda: wifi.connect_new("Home", "myhomepsk"), lambda: wifi.connect_saved("Home")],
    ids=["connect_new", "connect_saved"],
)
def test_hardening_failure_does_not_block_connect(stash_path, nmcli, connect):
    """Profile hardening is best-effort: it never turns a successful user
    connect into a failed one."""
    with patch.object(wifi, "_run_nmcli", side_effect=nmcli):
        ok, _ = connect()

    assert ok is True


def test_connect_new_retries_hidden_on_ssid_lookup_failure(
    stash_path, monkeypatch,
):
    """Manual join should work for hidden SSIDs and scan-suppressed
    radios: if nmcli can't find the SSID in the scan cache, retry with
    `hidden yes` before rollback/cleanup."""

    calls: list[list[str]] = []

    def nmcli_side_effect(cmd, *args, **kwargs):
        calls.append(list(cmd))
        if cmd[-2:] == ["hidden", "yes"]:
            return _mock_proc(returncode=0)
        if "connect" in cmd:
            return _mock_proc(
                returncode=10,
                stderr="Error: No network with SSID 'HiddenHome' found\n",
            )
        if cmd[:2] == ["nmcli", "-s"]:
            return _saved_profile("HiddenHome", "myhomepsk", "wpa-psk")
        return _mock_proc()

    with patch.object(wifi, "_run_nmcli", side_effect=nmcli_side_effect):
        ok, msg = wifi.connect_new("HiddenHome", "myhomepsk")

    assert ok is True
    assert "HiddenHome" in msg
    assert any(call[-2:] == ["hidden", "yes"] for call in calls)
    stash = wifi_guardian_persistence.read_stash(stash_path)
    assert stash is not None
    assert stash.ssid == "HiddenHome"
    assert stash.psk == "myhomepsk"


def test_connect_new_explicit_hidden_uses_hidden_yes(stash_path, monkeypatch):
    """The manual form's Hidden checkbox should go straight to
    `hidden yes` without depending on the retry heuristic."""

    calls: list[list[str]] = []

    def nmcli_side_effect(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return _mock_proc(returncode=0)

    with patch.object(wifi, "_run_nmcli", side_effect=nmcli_side_effect):
        ok, _ = wifi.connect_new("HiddenHome", "p", hidden=True)

    assert ok is True
    connect_calls = [call for call in calls if "connect" in call]
    assert connect_calls
    assert connect_calls[0][-2:] == ["hidden", "yes"]


def test_connect_new_failure_does_not_write_stash(stash_path):
    """nmcli returns non-zero → connect failed → stash unchanged. The
    user is in some rollback state; we mustn't promise recovery for a
    network we couldn't establish."""

    side_effect = _scripted_nmcli([
        _mock_proc(),  # _current_wifi
        _mock_proc(),  # _profile_exists
        _mock_proc(returncode=4,
                   stderr="Error: Connection activation failed: (4) ...\n"),
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        ok, _ = wifi.connect_new("Home", "wrongpsk")

    assert ok is False
    assert not stash_path.exists()


def test_connect_new_stash_failure_does_not_block_connect(
    stash_path, monkeypatch, caplog,
):
    """If the stash write itself blows up (full disk, permission flip),
    the user's WiFi is up and we must not flip the connect to False.
    Log a warning so doctor surfaces the drift."""

    side_effect = _scripted_nmcli([
        _mock_proc(),  # _current_wifi
        _mock_proc(),  # _profile_exists
        _mock_proc(returncode=0),  # connect
        _mock_proc(),  # _current_wifi
        _mock_proc(returncode=0),  # _harden_wifi_profile
        _saved_profile("Home", "p", "wpa-psk"),  # _read_profile_secrets
    ])

    def boom(*args, **kwargs):
        raise OSError("simulated full disk")

    with patch.object(wifi, "_run_nmcli", side_effect=side_effect), \
         patch.object(
             wifi_guardian_persistence, "write_stash", side_effect=boom,
         ):
        with caplog.at_level("WARNING"):
            ok, _ = wifi.connect_new("Home", "p")

    assert ok is True  # MUST stay True — stash failure can't block.
    assert event_records(caplog, "wifi_guardian.stash_write_failed")


def test_connect_new_psk_never_in_log_records(stash_path, caplog):
    """The wizard's connect hook persists the PSK to disk; verify the
    PSK does NOT then appear in any log line emitted by the hook
    itself."""
    psk = "super-secret-pin-xx99"

    side_effect = _scripted_nmcli([
        _mock_proc(),
        _mock_proc(),
        _mock_proc(returncode=0),
        _mock_proc(),  # _current_wifi
        _mock_proc(returncode=0),  # _harden_wifi_profile
        _saved_profile("Home", psk, "wpa-psk"),  # _read_profile_secrets
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        with caplog.at_level("DEBUG"):
            wifi.connect_new("Home", psk)

    # Without a stash write, the absence pin below holds vacuously.
    assert stash_path.exists()
    for record in caplog.records:
        assert psk not in record.getMessage()


# ====== connect_saved hook ======


def test_connect_saved_refreshes_stash_from_nmcli_secrets(stash_path):
    """User clicks a Saved-network row in the wizard. The PSK lives in
    NM's keyfile, not on the wire. The hook reads it via `nmcli -s` and
    refreshes the stash."""

    side_effect = _scripted_nmcli([
        _mock_proc(returncode=0),  # connection up
        _mock_proc(returncode=0),  # _harden_wifi_profile
        _saved_profile("HomeRealSSID", "nmstoredpsk", "wpa-psk"),  # _read_profile_secrets
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        ok, _ = wifi.connect_saved("netplan-wlan0-Home")

    assert ok is True
    stash = wifi_guardian_persistence.read_stash(stash_path)
    assert stash is not None
    # The stash carries the SSID, not the NM profile name.
    assert stash.ssid == "HomeRealSSID"
    assert stash.psk == "nmstoredpsk"
    assert stash.key_mgmt == "wpa-psk"


def test_connect_saved_failure_does_not_touch_stash(stash_path):
    """`nmcli connection up` failed → don't refresh the stash. Mirrors
    connect_new's failure path."""

    # Pre-write a stash so we can assert it's UNTOUCHED.
    wifi_guardian_persistence.write_stash(
        stash_path, "PriorNet", "priorpsk", "wpa-psk",
    )

    side_effect = _scripted_nmcli([
        _mock_proc(returncode=4, stderr="Error: failed\n"),
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        ok, _ = wifi.connect_saved("SomeProfile")

    assert ok is False
    stash = wifi_guardian_persistence.read_stash(stash_path)
    assert stash is not None
    assert stash.ssid == "PriorNet"


# ====== forget hook ======


@pytest.mark.parametrize(
    ("forgotten_ssid", "delete_rc", "ok", "stash_kept"),
    [
        pytest.param("Home", 0, True, False, id="same_ssid_clears"),
        pytest.param("GuestNet", 0, True, True, id="other_ssid_kept"),
        pytest.param("Home", 1, False, True, id="failed_delete_kept"),
    ],
)
def test_forget_clears_only_the_stash_of_the_forgotten_network(
    stash_path, forgotten_ssid, delete_rc, ok, stash_kept,
):
    """The next-boot guardian must not recreate a network the user just
    forgot, nor lose recovery for another one."""
    wifi_guardian_persistence.write_stash(stash_path, "Home", "p", "wpa-psk")
    assert stash_path.exists()
    side_effect = _scripted_nmcli([
        _mock_proc(returncode=0, stdout=f"802-11-wireless.ssid:{forgotten_ssid}\n"),
        _mock_proc(returncode=delete_rc),
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        result, _ = wifi.forget(forgotten_ssid)

    assert result is ok
    stash = wifi_guardian_persistence.read_stash(stash_path)
    if stash_kept:
        assert stash is not None
        assert stash.ssid == "Home"
    else:
        assert not stash_path.exists()


def test_forget_without_a_stash_succeeds(stash_path):
    side_effect = _scripted_nmcli([
        _mock_proc(returncode=0, stdout="802-11-wireless.ssid:Home\n"),
        _mock_proc(returncode=0),
    ])
    with patch.object(wifi, "_run_nmcli", side_effect=side_effect):
        ok, _ = wifi.forget("Home")
    assert ok is True
