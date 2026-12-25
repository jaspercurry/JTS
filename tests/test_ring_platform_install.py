# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Behavior pins for deploy/lib/install/ring-platform.sh (audio-graph
consolidation P1).
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RING_PLATFORM_SH = ROOT / "deploy" / "lib" / "install" / "ring-platform.sh"
BUILD_SANDBOX_SH = RING_PLATFORM_SH.with_name("build-sandbox.sh")
SO_NAME = "libasound_module_pcm_jts_ring.so"


def _provenance_preamble(tmp_path: Path) -> str:
    return (
        f'JTS_RING_IOPLUG_PROVENANCE="{tmp_path}/ring-ioplug.provenance"\n'
        "export JTS_RING_IOPLUG_PROVENANCE"
    )


def _has_bash() -> bool:
    return shutil.which("bash") is not None


# --- the provenance helpers, EXECUTED ---------------------------------------
#
# `_jts_ring_ioplug_caps` interrogates the built artifact for diagnostic string
# literals the compiler embedded at each conf.d field's parse site, and
# `record_ring_ioplug_provenance` / `revoke_ring_ioplug_provenance` write and
# withdraw the installer's claim about it. Everything downstream — the doctor's
# provenance verdict and the coupling reconciler's fail-closed capability gate —
# reads what these three produce, so they are run rather than eyeballed.
#
# The markers are pinned against the C source in test_ring_ioplug_provenance.py;
# what is proven HERE is that the shell actually finds them and emits the record
# the Python reader parses.
_CAP_FORMAT_MARKER = "format %s unsupported (S16_LE|S32_LE)"
_CAP_CHANNELS_MARKER = "channels out of range 2..=8"


def _run_sh(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    script = f"""
set -euo pipefail
REPO_DIR="{tmp_path}/repo"
BUILD_USER="nobody"
JTS_RING_ALSA_PLUGIN_DIR="{tmp_path}/plugindir"
{_provenance_preamble(tmp_path)}
source "{RING_PLATFORM_SH}"
{body}
"""
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )


def _fake_so(tmp_path: Path, *, markers: tuple[str, ...]) -> Path:
    so = tmp_path / "fake.so"
    blob = b"\x7fELF\x02\x01\x01\x00\x00\xff\xfe"
    for m in markers:
        blob += b"\x00" + m.encode() + b"\x00\xfe"
    so.write_bytes(blob + b"\x00\x01\x02")
    return so


@pytest.mark.skipif(not _has_bash(), reason="bash required")
@pytest.mark.parametrize(
    ("markers", "expected"),
    [
        ((), ""),
        ((_CAP_FORMAT_MARKER,), "wire_format"),
        ((_CAP_CHANNELS_MARKER,), "wire_channels"),
        ((_CAP_FORMAT_MARKER, _CAP_CHANNELS_MARKER), "wire_format,wire_channels"),
    ],
)
def test_caps_probe_reads_capabilities_off_the_artifact(tmp_path, markers, expected):
    """One case per capability subset, INCLUDING the empty one."""
    so = _fake_so(tmp_path, markers=markers)
    proc = _run_sh(tmp_path, f'_jts_ring_ioplug_caps "{so}"')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == expected


@pytest.mark.skipif(not _has_bash(), reason="bash required")
def test_record_then_revoke_round_trips_through_the_python_reader(tmp_path):
    """The installer WRITES what jasper.route.ring_assets READS, and revoke undoes it."""
    from jasper.route import ring_assets

    so = _fake_so(tmp_path, markers=(_CAP_FORMAT_MARKER, _CAP_CHANNELS_MARKER))
    provenance = tmp_path / "ring-ioplug.provenance"

    proc = _run_sh(tmp_path, f'record_ring_ioplug_provenance "{so}" deadbeefcafe')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "recorded ioplug provenance" in proc.stdout
    assert "caps=[wire_format,wire_channels]" in proc.stdout

    record = ring_assets.read_ring_ioplug_provenance(str(provenance))
    assert record.recorded is True
    assert record.sha256 == "deadbeefcafe"
    assert record.caps == {
        ring_assets.RING_CAP_WIRE_FORMAT,
        ring_assets.RING_CAP_WIRE_CHANNELS,
    }

    # Twice: a first build that fails has no record to withdraw.
    proc = _run_sh(tmp_path, "revoke_ring_ioplug_provenance; revoke_ring_ioplug_provenance")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not provenance.exists()
    assert ring_assets.read_ring_ioplug_provenance(str(provenance)).recorded is False


@pytest.mark.skipif(not _has_bash(), reason="bash required")
def test_recording_an_uncapable_plugin_is_a_record_with_no_caps(tmp_path):
    """VOUCHED and CAPABILITY-LESS are two different facts."""
    from jasper.route import ring_assets

    so = _fake_so(tmp_path, markers=())
    proc = _run_sh(tmp_path, f'record_ring_ioplug_provenance "{so}" abc123')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "caps=[none]" in proc.stdout, "the transcript must not print an empty []"

    record = ring_assets.read_ring_ioplug_provenance(
        str(tmp_path / "ring-ioplug.provenance")
    )
    assert record.recorded is True
    assert record.caps == frozenset()


@pytest.mark.skipif(not _has_bash(), reason="bash required")
@pytest.mark.parametrize("build_rc", [1, 0], ids=["build_failed", "no_artifact"])
def test_a_non_producing_build_keeps_the_prior_so_and_revokes_its_record(
    tmp_path, build_rc
):
    plugin_dir = tmp_path / "plugindir"
    plugin_dir.mkdir()
    repo_src = tmp_path / "repo" / "c" / "jts-ring-ioplug"
    repo_src.mkdir(parents=True)
    dest_so = plugin_dir / SO_NAME
    dest_so.write_bytes(b"\x7fELF stale so")
    record = tmp_path / "ring-ioplug.provenance"
    record.write_text("JTS_RING_IOPLUG_SHA256=old\n", encoding="utf-8")

    script = f"""
set -euo pipefail
REPO_DIR="{tmp_path}/repo"
BUILD_USER="nobody"
JTS_RING_ALSA_PLUGIN_DIR="{plugin_dir}"
export JTS_RING_ALSA_PLUGIN_DIR
{_provenance_preamble(tmp_path)}
mkdir() {{ :; }}
chown() {{ :; }}
rsync() {{ :; }}
# rm is intentionally NOT stubbed here, so a stray `rm -f "${{so_dest}}"` in the failure branch would
# really delete the file and fail this test. That is also why the provenance override above is
# load-bearing rather than belt: the revoke on this path runs a REAL rm, and without the override
# its target is /var/lib/jasper/ring-ioplug.provenance on the host running the test.
sudo() {{ :; }}
source "{BUILD_SANDBOX_SH}"
source "{RING_PLATFORM_SH}"
run_contained_build() {{ return {build_rc}; }}
park_units_before_build() {{ :; }}
build_install_jts_ring_ioplug
"""
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert dest_so.exists(), "failure branch must not remove the prior .so"
    assert not record.exists(), "a non-producing build must revoke the record"


@pytest.mark.skipif(not _has_bash(), reason="bash required")
def test_record_provenance_does_not_rechmod_an_existing_state_dir(tmp_path):
    """The default provenance path's parent is STATE_DIR itself
    (/var/lib/jasper), so `install -d -m 0755 "$(dirname "$JTS_RING_IOPLUG_PROVENANCE")"`
    re-chmods an EXISTING STATE_DIR on every deploy — the same trap #3879/#3930
    closed elsewhere, left open here."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_dir.chmod(0o770)  # mkdir(mode=...) is masked by umask; chmod isn't
    provenance = state_dir / "ring-ioplug.provenance"
    so = _fake_so(tmp_path, markers=())

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "install.calls"
    fake_install = bin_dir / "install"
    fake_install.write_text(
        "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> "
        + shlex.quote(str(calls))
        + "\nexit 0\n",
        encoding="utf-8",
    )
    fake_install.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    script = f"""
set -euo pipefail
REPO_DIR="{tmp_path}/repo"
BUILD_USER="nobody"
JTS_RING_ALSA_PLUGIN_DIR="{tmp_path}/plugindir"
JTS_RING_IOPLUG_PROVENANCE="{provenance}"
export JTS_RING_IOPLUG_PROVENANCE
source "{RING_PLATFORM_SH}"
record_ring_ioplug_provenance "{so}" deadbeef
"""
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not calls.exists(), (
        "record_ring_ioplug_provenance called `install -d` on an existing "
        f"parent dir: {calls.read_text(encoding='utf-8') if calls.exists() else ''}"
    )
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o770
