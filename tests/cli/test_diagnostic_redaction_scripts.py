# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from jasper.cli.doctor.secret_compartments import COMPARTMENTS
from tests.shell_runner import run_bash


ROOT = Path(__file__).resolve().parents[2]
_REDACTION_LIB = ROOT / "scripts" / "_diagnostic_redaction.sh"


@functools.lru_cache(maxsize=None)
def _secret_env_files() -> tuple[str, ...]:
    """The shared file list, read out of the bash lib itself.

    Tuple, not list: lru_cache hands every caller the same object.
    """
    proc = subprocess.run(
        ["bash", "-c", f'. "{_REDACTION_LIB}"; printf "%s\\n" "${{JASPER_SECRET_ENV_FILES[@]}}"'],
        capture_output=True,
        text=True,
        check=True,
    )
    return tuple(proc.stdout.splitlines())


def test_pi_bundle_redacts_unit_files_before_packaging():
    text = (ROOT / "scripts" / "pi-bundle.sh").read_text()
    assert "redact_jasper_diagnostics < \"$src\" > \"$DIR/${unit}\"" in text
    assert 'cp /etc/systemd/system/jasper-voice.service "$DIR/"' not in text


def test_pi_bundle_redacts_every_text_it_collects(tmp_path):
    """Each tool, each config file and the one listed secret file hold a key here."""
    secret = "OPENAI_API_KEY=sk-live1234567890"
    for script in ("pi-bundle.sh", _REDACTION_LIB.name):
        shutil.copy(ROOT / "scripts" / script, tmp_path)
    keys = tmp_path / "voice_keys.env"
    keys.write_text(f"{secret}\n")
    with (tmp_path / _REDACTION_LIB.name).open("a") as lib:
        lib.write(f"JASPER_SECRET_ENV_FILES=('{keys}')\n")
    listing = '[[ "$1" != list-unit-files ]] || { echo "jasper-voice.service enabled enabled"; exit 0; }'
    config = '[[ "${1-}" == /etc/* || "${1-}" == /var/* ]] || exec /bin/cat "$@"'
    for tool, first in {"systemctl": listing, "cat": config, "date": f"echo {tmp_path.name}-{os.getpid()}; exit 0",
                        **dict.fromkeys(("journalctl", "dmesg", "aplay", "arecord", "sqlite3", "uname"), "")}.items():
        stub = tmp_path / tool
        stub.write_text(f"#!/bin/bash\n{first}\necho ' {secret}'\n")
        stub.chmod(0o755)
    # COPYFILE_DISABLE: else the tar of a Mac adds a binary file for each text.
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "COPYFILE_DISABLE": "1"}

    result = run_bash([str(tmp_path / "pi-bundle.sh")], env=env, timeout=30)

    assert result.returncode == 0, result.stderr
    tarball = Path(result.stdout.splitlines()[-1])
    with tarfile.open(tarball) as bundle:
        texts = {Path(member.name).name: bundle.extractfile(member).read().decode()
                 for member in bundle if member.isfile()}
    tarball.unlink()
    assert not [name for name, text in texts.items() if "sk-live" in text]
    assert {name for name, text in texts.items() if "OPENAI_API_KEY=<redacted>" in text} == {
        "jasper-voice.log", "combined.log", "dmesg.log", "jasper.env.txt", "camilladsp.yml",
        "camilladsp-statefile.yml", "asoundrc", "snd-aloop.conf", "alsa-devices.txt",
        "systemctl-status.txt", "recent-sessions.txt", "versions.txt"}


def test_fetch_logs_does_not_capture_all_sudo_commands():
    text = (ROOT / "scripts" / "fetch-pi-logs.sh").read_text()
    # Previous-boot forensics should capture only safe operator command
    # breadcrumbs. Broad sudo/COMMAND collection can leak passwords,
    # bearer tokens, or other arbitrary command arguments into ./logs/.
    assert "power|sudo|COMMAND=" not in text
    assert "sudo\\[[0-9]+\\]:.*COMMAND=" in text
    assert "--unit=jts-diagnostic-" in text
    assert "<diagnostic-command-redacted>" in text
    assert "/home/pi/jts/scripts/" not in text


def test_diagnostic_scripts_parse_as_bash():
    for script in (
        ROOT / "scripts" / "_diagnostic_redaction.sh",
        ROOT / "scripts" / "fetch-pi-logs.sh",
        ROOT / "scripts" / "pi-bundle.sh",
        ROOT / "scripts" / "pi-run-diagnostic.sh",
        # tail-pi-logs.sh is not pinned here: it's one of
        # test_pi_script_shared_defaults.py's SCRIPT_NAMES, already covered
        # by that file's test_pi_target_scripts_are_valid_bash.
    ):
        subprocess.run(["bash", "-n", str(script)], check=True)


def test_secret_file_array_covers_every_compartment_env_file(monkeypatch):
    """fetch-pi-logs.sh and pi-bundle.sh must not silently drift behind the
    doctor's own secret-compartment inventory."""
    for var in (
        "JASPER_SPOTIFY_ACCOUNTS_PATH",
        "JASPER_GOOGLE_ACCOUNTS_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    array = set(_secret_env_files())
    # Only the KEY=value (`.env`) compartment files share the array's own
    # shape — the JSON/token-cache files in the same compartments have no
    # such shape and are excluded the same way the array itself is.
    compartment_env_files = {
        f
        for compartment in COMPARTMENTS
        for f, _ in compartment.resolved_files()
        if f.endswith(".env")
    }
    missing = compartment_env_files - array
    assert not missing, f"compartment KEY=value files missing from the array: {missing}"


def test_secret_file_array_has_no_raw_value_file():
    """Every entry must be a KEY=value file: the redactor keys on names, so
    a raw-value file (no `=`-delimited shape) would leak its whole content
    unscrubbed."""
    array = _secret_env_files()
    for entry in array:
        assert entry.endswith(".env"), f"not a KEY=value file: {entry}"


def test_tail_pi_logs_redacts_the_live_stream(tmp_path):
    """The one streaming path with no on-disk copy must still redact — on
    both stdio streams, keeping a trailing unterminated line. A fake `ssh`
    on PATH stands in for the remote journalctl -f."""
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(
        "#!/bin/sh\n"
        "printf 'voice[1]: rejected OPENAI_API_KEY=sk-live1234567890 invalid\\n'\n"
        "printf 'mux[2]: rejected GEMINI_API_KEY=sk-shadow0987654321 invalid\\n' 1>&2\n"
        "printf 'END-OF-STREAM-MARKER-NO-NEWLINE'\n"
    )
    fake_ssh.chmod(0o755)

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "tail-pi-logs.sh")],
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PI_HOST": "test-pi.invalid",
            "PI_USER": "test-user",
            "HOME": os.environ.get("HOME", ""),
        },
    )

    combined = proc.stdout + proc.stderr
    assert "sk-live1234567890" not in combined
    assert "sk-shadow0987654321" not in combined
    assert "OPENAI_API_KEY=<redacted>" in combined
    assert "GEMINI_API_KEY=<redacted>" in combined
    assert "END-OF-STREAM-MARKER-NO-NEWLINE" in proc.stdout


def _fetch_logs_command_redaction_pattern() -> str:
    """The exact sed -E program fetch-pi-logs.sh uses to strip diagnostic
    command content from sudo audit COMMAND= lines, read live from the
    script -- so this test breaks the moment the marker the two scripts
    agree on drifts apart."""
    text = (ROOT / "scripts" / "fetch-pi-logs.sh").read_text()
    match = re.search(r"sed -E '([^']*)'", text)
    assert match, "fetch-pi-logs.sh: expected one sed -E '...' redaction pattern"
    return match.group(1)


def _pi_run_diagnostic_remote_command(tmp_path: Path, *shape: str, stdin: str = "") -> str:
    """The exact remote command string pi-run-diagnostic.sh sends over ssh
    for `-- shape...`, captured via a fake `ssh` on PATH that logs its last
    argument (the assembled systemd-run command line) instead of
    connecting anywhere."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log = tmp_path / "ssh-command.log"
    ssh_stub = fake_bin / "ssh"
    ssh_stub.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'printf \'%s\' "${@: -1}" > "$FAKE_COMMAND_LOG"\nexit 0\n'
    )
    ssh_stub.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    env["PI_HOST"] = "explicit.invalid"
    env["PI_USER"] = "operator"
    env["FAKE_COMMAND_LOG"] = str(log)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "pi-run-diagnostic.sh"), "--", *shape],
        env=env, capture_output=True, text=True, timeout=10, input=stdin,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return log.read_text()


@pytest.mark.parametrize(
    ("shape", "needle"),
    [
        (("uname", "-a"), "uname -a"),
        (("bash", "-lc", "journalctl -b -1 -k | tail -80"), "journalctl"),
        (("/opt/jasper/.venv/bin/python", "-"), "/opt/jasper/.venv/bin/python"),
    ],
    ids=["uname", "bash-lc-pipe", "python-heredoc"],
)
def test_diagnostic_command_redaction_matches_pi_run_diagnostic_construction(
    tmp_path: Path, shape: tuple[str, ...], needle: str,
) -> None:
    """#4912 review: pi-run-diagnostic.sh's remote command must always carry
    the "-- /usr/bin/bash -lc " marker fetch-pi-logs.sh's redaction keys on,
    whatever shape the diagnostic argv takes -- otherwise the raw command
    (which may contain operator-typed secrets) lands unredacted in
    ./logs/."""
    remote_command = _pi_run_diagnostic_remote_command(tmp_path, *shape)
    synthetic_audit_line = (
        "Sep 10 08:00:00 jts3 sudo[12345]: pi : TTY=pts/0 ; "
        "PWD=/home/pi/jts ; USER=root ; COMMAND="
        + remote_command.removeprefix("sudo ")
    )

    result = subprocess.run(
        ["sed", "-E", _fetch_logs_command_redaction_pattern()],
        input=synthetic_audit_line,
        capture_output=True, text=True, timeout=10, check=True,
    )

    assert needle not in result.stdout
    assert "<diagnostic-command-redacted>" in result.stdout
    # The redaction must strip only the diagnostic tail, not the whole line.
    assert "--unit=jts-diagnostic-" in result.stdout
