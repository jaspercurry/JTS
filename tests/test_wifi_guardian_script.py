# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from jasper.net.wifi_guardian_persistence import read_stash, write_stash


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "bin" / "jasper-wifi-guardian"


def _fake_nmcli(tmp_path: Path) -> tuple[Path, Path]:
    """Logs its argv, and its stdin under `--ask`; env vars hold its answers."""
    log = tmp_path / "nmcli.log"
    fake = tmp_path / "nmcli"
    fake.write_text(r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$JASPER_NMCLI_LOG"

# Walk argv recognizing:
#  - flag-with-arg: -t -s --terse --show-secrets (no consume next)
#  - flag-with-arg-consumes-next: -f --fields --wait
#  - field-name: 802-11-* (positional-looking but actually a field arg
#    that follows -f / --fields)
#  - positional: everything else
# This lets us recover the dispatch tokens (op, sub, target) cleanly.
positional=()
skip_next=0
for a in "$@"; do
    if [[ "$skip_next" == "1" ]]; then
        skip_next=0
        continue
    fi
    case "$a" in
        -t|-s|--terse|--show-secrets|--active) ;;
        -f|--fields|--wait)
            skip_next=1
            ;;
        802-11-*) ;;
        *)
            # only count actual operands after the flags
            if [[ "${a:0:1}" == "-" ]]; then
                continue
            fi
            positional+=("$a")
            ;;
    esac
done

# Whether --active or --ask appeared anywhere in argv (separate from
# positional walking because nmcli accepts --active positionally too).
active_flag=0
ask_flag=0
for a in "$@"; do
    [[ "$a" == "--active" ]] && active_flag=1
    [[ "$a" == "--ask" ]] && ask_flag=1
done

# Print canned stdout based on what's being asked.
op="${positional[0]:-}"
sub="${positional[1]:-}"
case "$op $sub" in
    "connection show")
        third="${positional[2]:-}"
        if [[ "$active_flag" == "1" ]]; then
            printf '%s' "${JASPER_NMCLI_ACTIVE:-}"
        elif [[ -z "$third" ]]; then
            printf '%s' "${JASPER_NMCLI_ALL_PROFILES:-}"
        else
            # `connection show <NAME>` — return SSID lookup
            printf '%s' "${JASPER_NMCLI_PROFILE_DETAILS:-}"
        fi
        ;;
    "device wifi")
        # `[--ask] device wifi connect <SSID>`. Like nmcli, read the PSK
        # prompt from stdin only under --ask. Echo it on stdout as a
        # non-tty prompt might, and fail as nmcli does on a wrong PSK
        # when it is not the network's JASPER_NMCLI_PSK.
        if [[ "$ask_flag" == "1" ]]; then
            cat >> "${JASPER_NMCLI_LOG}.stdin"
            IFS= read -r psk < "${JASPER_NMCLI_LOG}.stdin"
            printf 'Password: %s\n' "$psk"
            if [[ "$psk" != "${JASPER_NMCLI_PSK:-$psk}" ]]; then
                echo "Error: Connection activation failed: (7) Secrets were required, but not provided." >&2
                exit 4
            fi
        fi
        if [[ -n "${JASPER_NMCLI_CONNECT_STDERR:-}" ]]; then
            printf '%s' "${JASPER_NMCLI_CONNECT_STDERR}" >&2
        fi
        exit "${JASPER_NMCLI_CONNECT_RC:-0}"
        ;;
    "connection up")
        exit "${JASPER_NMCLI_UP_RC:-0}"
        ;;
    "connection delete")
        exit 0
        ;;
esac
exit 0
""")
    fake.chmod(0o755)
    return fake, log


def _run_guardian(
    tmp_path: Path,
    stash_contents: str | None,
    *,
    nmcli_env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    fake_nmcli, nmcli_log = _fake_nmcli(tmp_path)
    stash_path = tmp_path / "wifi_guardian.env"
    if stash_contents is not None:
        stash_path.write_text(stash_contents)
    env = os.environ.copy()
    env.update({
        "JASPER_WIFI_STASH_FILE": str(stash_path),
        "JASPER_NMCLI": str(fake_nmcli),
        "JASPER_NMCLI_LOG": str(nmcli_log),
    })
    if nmcli_env:
        env.update(nmcli_env)
    proc = subprocess.run(
        ["bash", str(SCRIPT), *(args or [])],
        check=False,
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=60,
    )
    return proc, nmcli_log


def _stash(ssid: str = "Home", psk: str = "p", key_mgmt: str = "wpa-psk") -> str:
    return (
        f"JASPER_WIFI_SSID={ssid}\n"
        f"JASPER_WIFI_PSK={psk}\n"
        f"JASPER_WIFI_KEY_MGMT={key_mgmt}\n"
    )


def _nmcli_log(p: Path) -> str:
    return p.read_text() if p.exists() else ""


def _nmcli_stdin(p: Path) -> str:
    stdin = p.with_name(p.name + ".stdin")
    return stdin.read_text() if stdin.exists() else ""


def test_guardian_no_stash_is_noop(tmp_path):
    """The unit's ConditionPathExists= skips this case; a manual run does not."""
    proc, _ = _run_guardian(tmp_path, stash_contents=None)
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.absent" in proc.stderr


def test_guardian_empty_stash_is_noop(tmp_path):
    """An operator can clear the SSID by hand."""
    proc, _ = _run_guardian(tmp_path, stash_contents="JASPER_WIFI_SSID=\n")
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.absent" in proc.stderr
    assert "stash_empty" in proc.stderr


def test_guardian_fails_loudly_when_env_file_lib_is_unusable(tmp_path):
    """ext4 journal recovery can leave a zero-length lib file. That loss must not read as
    a stash that the operator cleared."""
    empty_lib = tmp_path / "jasper-env-file.sh"
    empty_lib.write_text("")
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home", psk="myhomepsk", key_mgmt="wpa-psk"),
        nmcli_env={"JASPER_ENV_FILE_LIB": str(empty_lib)},
    )
    assert proc.returncode == 66
    assert "event=wifi_guardian.lib_missing" in proc.stderr
    # The lib-file-absent case has the same event name.
    assert "reason=unusable" in proc.stderr
    assert "event=wifi_guardian.absent" not in proc.stderr
    assert _nmcli_log(log) == ""


def test_guardian_steady_state(tmp_path):
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home"),
        nmcli_env={
            # nmcli -t -f TYPE,NAME --active → "<type>:<name>".
            "JASPER_NMCLI_ACTIVE": "802-11-wireless:Home\n",
            "JASPER_NMCLI_PROFILE_DETAILS": "802-11-wireless.ssid:Home\n",
            "JASPER_NMCLI_ALL_PROFILES": "Home\n",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.steady_state" in proc.stderr
    nm = _nmcli_log(log)
    assert "device wifi connect" not in nm
    assert "connection up Home" not in nm


def test_guardian_stash_stale_does_not_stomp(tmp_path):
    """The user can be on `Cafe` by hand, over SSH: the guardian must not cut that link."""
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "802-11-wireless:Cafe\n",
            "JASPER_NMCLI_PROFILE_DETAILS": "802-11-wireless.ssid:Cafe\n",
            "JASPER_NMCLI_ALL_PROFILES": "Cafe\n",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.stash_stale" in proc.stderr
    assert "active=Cafe" in proc.stderr
    assert "stash=Home" in proc.stderr
    nm = _nmcli_log(log)
    assert "device wifi connect Home" not in nm
    assert "connection down" not in nm


def test_guardian_activates_present_profile(tmp_path):
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "Home\nGuest\n",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.activate" in proc.stderr
    assert "event=wifi_guardian.activate_ok" in proc.stderr
    nm = _nmcli_log(log)
    assert "connection up Home" in nm
    # `device wifi connect` would create a NEW profile and could clobber the saved PSK.
    assert "device wifi connect" not in nm
    # Hardened, so the next flap does not use up NetworkManager's default retries.
    assert "connection modify Home" in nm
    assert "connection.autoconnect-retries 0" in nm


def test_guardian_matches_profile_with_colon_in_ssid(tmp_path):
    """A name cut at its colon would fall through to recreate and make a duplicate."""
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Cafe:Work"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            # nmcli -t -f NAME escapes the literal ':' in the profile name.
            "JASPER_NMCLI_ALL_PROFILES": "Cafe\\:Work\nGuest\n",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.activate_ok" in proc.stderr
    assert "profile=Cafe:Work" in proc.stderr
    nm = _nmcli_log(log)
    assert "connection up Cafe:Work" in nm
    assert "device wifi connect" not in nm


def test_guardian_matches_netplan_profile_by_ssid(tmp_path):
    """Pi Imager and netplan do not name a profile after its SSID."""
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "netplan-wlan0-Home\nGuest\n",
            "JASPER_NMCLI_PROFILE_DETAILS": "802-11-wireless.ssid:Home\n",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.activate" in proc.stderr
    assert "profile=netplan-wlan0-Home" in proc.stderr
    nm = _nmcli_log(log)
    assert "connection up netplan-wlan0-Home" in nm
    assert "device wifi connect" not in nm


def test_guardian_activate_failure_exits_nonzero(tmp_path):
    """The stashed PSK may be wrong now, so a recreate could stomp the good profile."""
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "Home\n",
            "JASPER_NMCLI_UP_RC": "4",
        },
    )
    assert proc.returncode == 1
    assert "event=wifi_guardian.activate_fail" in proc.stderr
    nm = _nmcli_log(log)
    assert "device wifi connect" not in nm


def test_guardian_recreates_missing_profile(tmp_path):
    """The wizard uses the same nmcli form."""
    psk = "synthetic-guardian-psk"
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home", psk=psk, key_mgmt="wpa-psk"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "",
            "JASPER_NMCLI_PSK": psk,
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.recreate_attempt" in proc.stderr
    assert "event=wifi_guardian.recreate_ok" in proc.stderr
    nm = _nmcli_log(log)
    assert "--wait 30 --ask device wifi connect Home" in nm
    assert _nmcli_stdin(log) == f"{psk}\n"
    # The fake echoes the PSK on its stdout, as a non-tty prompt might.
    assert psk not in nm + proc.stdout + proc.stderr
    # As resilient as a profile that the wizard makes.
    assert "connection modify Home" in nm
    assert "connection.autoconnect-retries 0" in nm


@pytest.mark.parametrize(
    "psk",
    [
        "pass word",
        # `<TMP>` makes the redirect ABSOLUTE: a relative canary would land in the
        # guardian's cwd (ROOT), where this test does not look.
        "$(id > <TMP>/pwned.txt)",
        "back`tick`",
        "semi;colon",
        "it's",
        "hash#tag",
        " leading dummy psk",
        r' "dummy\$literal"',
        r' "dummy\\path and \"quoted\" $value `tick`"',
    ],
)
def test_guardian_hands_nmcli_the_written_psk_verbatim(tmp_path, psk):
    """A WPA PSK is 8-63 printable ASCII, so spaces and shell metacharacters are legal."""
    psk = psk.replace("<TMP>", str(tmp_path))
    written = tmp_path / "written.env"
    write_stash(written, "Home", psk, "wpa-psk")
    stash = read_stash(written)
    assert stash is not None and stash.psk == psk
    proc, log = _run_guardian(
        tmp_path,
        written.read_text(encoding="utf-8"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.recreate_ok" in proc.stderr
    assert _nmcli_stdin(log) == f"{psk}\n"
    assert psk not in _nmcli_log(log)
    assert not (tmp_path / "pwned.txt").exists()


def test_guardian_recreates_open_network(tmp_path):
    """There is no PSK to feed nmcli, and the wizard does the same."""
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="GuestWifi", psk="", key_mgmt="none"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "event=wifi_guardian.recreate_ok" in proc.stderr
    nm = _nmcli_log(log)
    assert "device wifi connect GuestWifi" in nm
    assert "--ask" not in nm


def test_guardian_wrong_psk_fails_and_cleans_up_broken_profile(tmp_path):
    """`connect` creates the profile BEFORE it activates it, so each failed boot would
    leave one more."""
    psk = "wrong-synthetic-psk"
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="Home", psk=psk),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "",
            "JASPER_NMCLI_PSK": "right-synthetic-psk",
        },
    )
    assert proc.returncode == 4
    assert "event=wifi_guardian.recreate_fail" in proc.stderr
    nm = _nmcli_log(log)
    assert "connection delete Home" in nm
    assert psk not in nm + proc.stdout + proc.stderr


def test_guardian_skips_enterprise(tmp_path):
    """The stash does not hold the certificate identity."""
    proc, log = _run_guardian(
        tmp_path,
        _stash(ssid="EnterpriseNet", psk="ignored", key_mgmt="wpa-eap"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "",
        },
    )
    assert proc.returncode == 0
    assert "event=wifi_guardian.skip" in proc.stderr
    assert "reason=enterprise" in proc.stderr
    nm = _nmcli_log(log)
    assert "device wifi connect" not in nm


@pytest.mark.parametrize(
    "secret_psk",
    [
        "highly-confidential-psk-do-not-leak",
        # Regex metacharacters, and the separators that a sed splice could pick.
        r"pass\word",
        "my:pass word",
        "a.c d",
        "has[brack et",
        "*star*",
        "p/slash q",
    ],
)
def test_guardian_logs_redact_psk(tmp_path, secret_psk):
    """The PSK must never reach the log: operators paste journals into bug reports."""
    proc, _ = _run_guardian(
        tmp_path,
        _stash(ssid="Home", psk=secret_psk, key_mgmt="wpa-psk"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "",
            "JASPER_NMCLI_ALL_PROFILES": "",
            "JASPER_NMCLI_CONNECT_RC": "4",
            "JASPER_NMCLI_CONNECT_STDERR": (
                f"Error: device wifi connect '{secret_psk}' failed: "
                f"--password {secret_psk} rejected\n"
            ),
        },
    )
    # recreate_fail re-emits nmcli's own stderr.
    assert secret_psk not in proc.stderr
    assert "password ***" in proc.stderr


def test_guardian_log_emits_to_stderr_not_stdout(tmp_path):
    proc, _ = _run_guardian(tmp_path, stash_contents=None)
    assert "event=wifi_guardian.absent" in proc.stderr
    assert "event=wifi_guardian.absent" not in proc.stdout


def test_guardian_accepts_reason_argument(tmp_path):
    """The prefix is only on the `log()` lines, not on the `event=` lines."""
    proc, _ = _run_guardian(
        tmp_path,
        _stash(ssid="Home"),
        nmcli_env={
            "JASPER_NMCLI_ACTIVE": "802-11-wireless:Home\n",
            "JASPER_NMCLI_PROFILE_DETAILS": "802-11-wireless.ssid:Home\n",
            "JASPER_NMCLI_ALL_PROFILES": "Home\n",
        },
        args=["--reason", "systemd"],
    )
    assert proc.returncode == 0
    assert "jasper-wifi-guardian[systemd]:" in proc.stderr


def test_guardian_recreate_stderr_uses_private_mktemp():
    """The recreate path captures nmcli stderr (which can echo the PSK)."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert "2>/tmp/wifi-guardian.stderr" not in text
    assert "/tmp/wifi-guardian.stderr.$$" not in text
    assert "mktemp" in text
    assert 'trap ' in text and 'rm -f "$stderr_tmp"' in text


def test_guardian_unit_sets_private_tmp():
    """The recreate path's stderr temp file must not sit in the /tmp that every local
    user shares."""
    unit = (ROOT / "deploy/systemd/jasper-wifi-guardian.service").read_text(
        encoding="utf-8"
    )
    assert "PrivateTmp=true" in unit
