# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Installer compartment moves, permissions, and source cleanup."""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from jasper.cli.doctor.secret_compartments import COMPARTMENTS
from jasper.net.wifi_guardian_persistence import DEFAULT_PATH as WIFI_STASH
from jasper.platform.env_file import read_env_file
from tests._lock_holder import spawn_lock_holder

ROOT = Path(__file__).resolve().parents[2]
LIBS = [
    ROOT / "deploy" / "lib" / "jasper-env-file.sh",
    ROOT / "deploy" / "lib" / "install" / "state-and-secrets.sh",
]

# chgrp/chown/systemd-tmpfiles become no-ops; `install` emulates just enough
# of `install -d ... DIR` (mkdir -p) and skips the file-copy form.
_STUBS = r"""
chgrp() { :; }
chown() { :; }
systemd-tmpfiles() { :; }
install() {
  local d=0 dirs=()
  while [ $# -gt 0 ]; do
    case "$1" in
      -d) d=1; shift ;;
      -m|-g|-o) shift 2 ;;
      *) dirs+=("$1"); shift ;;
    esac
  done
  [ "$d" = 1 ] && mkdir -p "${dirs[@]}"
  return 0
}
"""

def _prep(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create + return the (etc, state, secrets) dirs. Tests must call this
    before writing fixture files (the migration treats these as pre-existing)."""
    dirs = tuple(tmp_path / d for d in ("etc", "state", "secrets"))
    for d in dirs:
        d.mkdir(exist_ok=True)
    (tmp_path / "intsecrets").mkdir(exist_ok=True)
    return dirs  # type: ignore[return-value]


def _run(tmp_path: Path, fn: str) -> subprocess.CompletedProcess[str]:
    _prep(tmp_path)
    env = {
        "PATH": os.environ["PATH"],
        "REPO_DIR": str(ROOT),
        "ENV_DIR": str(tmp_path / "etc"),
        "STATE_DIR": str(tmp_path / "state"),
        "SECRETS_DIR": str(tmp_path / "secrets"),
        "INTSECRETS_DIR": str(tmp_path / "intsecrets"),
    }
    sourced = "".join(f". {shlex.quote(str(lib))}\n" for lib in LIBS)
    return subprocess.run(
        ["/bin/bash", "-euc", f"{sourced}{_STUBS}\n{fn}"],
        env=env,
        capture_output=True,
        text=True,
    )


_MIGRATIONS = [
    ("migrate_voice_keys_split", "voice_keys.env", key)
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY")
] + [("migrate_google_routes_key", "google_routes.env", "GOOGLE_ROUTES_API_KEY")]


@pytest.mark.parametrize("fn,filename,key", _MIGRATIONS)
@pytest.mark.parametrize("value", ["operator-seed", ' space "quote" \\path ', "it's a seed", ""])
@pytest.mark.parametrize("canonical", [None, "wizard-key", ""])
def test_secret_move_preserves_values_and_removes_broad_copies(
    tmp_path: Path, fn: str, filename: str, key: str, value: str, canonical: str | None,
):
    etc, _state, secrets = _prep(tmp_path)
    broad, target = etc / "jasper.env", secrets / filename
    encoded = value.replace("\\", "\\\\").replace('"', '\\"')
    broad.write_text(f'JASPER_HOSTNAME=jts.local\n{key}=stale\n  {key} = "{encoded}"\r\n')
    broad.chmod(0o640)
    if canonical is not None:
        target.write_text(f"{key}={canonical}\n" if canonical else f"{key}=''\n")  # jasper_env_quote_value's empty
        target.chmod(0o640)
    owner = (broad.stat().st_uid, broad.stat().st_gid)
    assigned = canonical or value
    for _ in range(2):
        proc = _run(tmp_path, fn)
        assert proc.returncode == 0, proc.stderr
        assert target.exists() is (canonical is not None or bool(value))
        assert read_env_file(target) == ({key: assigned} if target.exists() else {})
        assert read_env_file(broad) == {"JASPER_HOSTNAME": "jts.local", **({} if assigned else {key: ""})}
        for path in filter(Path.exists, (broad, target)):
            assert stat.S_IMODE(path.stat().st_mode) == 0o640
            assert (path.stat().st_uid, path.stat().st_gid) == owner
        assert not list(tmp_path.rglob("*.bak"))
        assert "operator-seed" not in proc.stdout + proc.stderr
        assert "wizard-key" not in proc.stdout + proc.stderr


@pytest.mark.parametrize("fn,filename,key", _MIGRATIONS)
@pytest.mark.parametrize("locked_file", ["source", "target"])
def test_secret_move_waits_for_other_writers(
    tmp_path: Path, fn: str, filename: str, key: str, locked_file: str,
):
    etc, _state, secrets = _prep(tmp_path)
    broad, target = etc / "jasper.env", secrets / filename
    broad.write_text(f"{key}=operator-seed\n")
    path = broad if locked_file == "source" else target
    addition = "KEEP=concurrent\n" if locked_file == "source" else f"{key}=wizard-key\n"
    with spawn_lock_holder(path, hold_seconds=0.5, write_back=addition):
        proc = _run(tmp_path, fn)
    assert proc.returncode == 0, proc.stderr
    assert read_env_file(target) == {key: "operator-seed" if locked_file == "source" else "wizard-key"}
    assert read_env_file(broad) == ({"KEEP": "concurrent"} if locked_file == "source" else {})


@pytest.mark.parametrize("fn,filename,key", _MIGRATIONS)
def test_secret_move_leaves_source_when_publish_fails(
    tmp_path: Path, fn: str, filename: str, key: str,
):
    etc, _state, secrets = _prep(tmp_path)
    broad = etc / "jasper.env"
    broad.write_text(f"{key}=operator-seed\n")
    proc = _run(tmp_path, f"mv() {{ return 1; }}\n{fn}")
    assert proc.returncode != 0
    assert read_env_file(broad) == {key: "operator-seed"}
    assert not (secrets / filename).exists()
    assert "operator-seed" not in proc.stdout + proc.stderr


@pytest.mark.parametrize("compartment", COMPARTMENTS, ids=lambda comp: comp.group)
def test_the_tmpfiles_spec_repairs_each_secret_that_the_doctor_checks(compartment):
    rows = {}
    for spec in ("jts-secrets.conf", "jts-intsecrets.conf"):
        for line in (ROOT / "deploy/tmpfiles" / spec).read_text().splitlines():
            if line and not line.startswith("#"):
                kind, path, *row, _age = line.split()
                rows[path] = [kind, *row]
    for path, _may_glob in compartment.resolved_files():
        assert rows[path] == ["z", "0640", "-", compartment.group]
        assert rows[str(Path(path).parent)] == ["d", "2770", "root", compartment.group]
    assert rows[WIFI_STASH] == ["z", "0600", "jasper-web", "jasper-secrets"]


@pytest.mark.skipif(
    shutil.which("systemd-tmpfiles") is None, reason="requires systemd-tmpfiles"
)
def test_a_reassert_narrows_each_secret_and_follows_no_link(tmp_path: Path):
    """The real tool on the shipped specs, with the test folders for the real ones and
    the owner and group of the test user."""
    _etc, _state, secrets = _prep(tmp_path)
    intsecrets = tmp_path / "intsecrets"
    files = [
        secrets / "google_credentials.env", secrets / "google/accounts.json",
        secrets / "google/tokens/J.json",
        intsecrets / "home_assistant.env", intsecrets / "spotify/caches/j.json",
    ]
    stash = secrets / "wifi_guardian.env"
    for path in (*files, stash):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("KEY=value\n")
        path.chmod(0o644)
    (secrets / "voice_keys.env").symlink_to(stash)

    proc = _run(tmp_path, """
systemd-tmpfiles() {
    sed -E -e "s|/var/lib/jasper-secrets|$SECRETS_DIR|" \\
        -e "s|/var/lib/jasper-intsecrets|$INTSECRETS_DIR|" \\
        -e 's/ (root|jasper-web|-) jasper-(int)?secrets -$/ - - -/' \\
        "$REPO_DIR/deploy/tmpfiles/${2##*/}" | command systemd-tmpfiles --create -
}
reassert_secrets_compartment_perms
reassert_intsecrets_compartment_perms
""")

    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(stash.stat().st_mode) == 0o600
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o640, path
        assert path.read_text() == "KEY=value\n"
