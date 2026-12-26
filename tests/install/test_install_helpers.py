# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bash helpers of deploy/install.sh; its guarded `main` lets a test source it."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from jasper.platform.env_load import parse_env_file
from tests.install_surface import (
    INSTALL_LIB_DIR as _INSTALL_LIB_DIR,
    INSTALL_SH as _INSTALL_SH,
    JASPER_GROUP_STUBS,
    REPO as REPO_ROOT,
    installer_shell_paths,
    installer_text,
)
from tests.shell_runner import run_bash


_RENDERERS_LIB = _INSTALL_LIB_DIR / "renderers.sh"


def _installer_shell_texts() -> dict[Path, str]:
    """install.sh and the deploy/lib/install/*.sh libs that it sources."""
    paths = installer_shell_paths()
    assert _RENDERERS_LIB in paths
    return {p: p.read_text(encoding="utf-8") for p in paths}


def _compute_min_free_kbytes(memtotal_kb: int) -> int:
    result = run_bash(
        ["-c",
         f"source {_INSTALL_SH} >/dev/null && _compute_min_free_kbytes {memtotal_kb}"],
        timeout=5,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"helper failed (rc={result.returncode}): {result.stderr}"
        )
    return int(result.stdout.strip())


def _render_install_asound_template(
    tmp_path: Path,
    *,
    output_dac_id: str,
    output_dac_card: str,
    output_dac_recognized: str = "1",
) -> tuple[str, str]:
    source = tmp_path / "asoundrc.jasper"
    dest = tmp_path / "asoundrc.rendered"
    source.write_text(
        "__OUTPUTD_DAC_PCM_BLOCK__\n"
        "__OUTPUTD_DAC_CTL_BLOCK__\n",
        encoding="utf-8",
    )
    script = (
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
        f"OUTPUT_DAC_CARD={shlex.quote(output_dac_card)} && "
        f"OUTPUT_DAC_ID={shlex.quote(output_dac_id)} && "
        f"OUTPUT_DAC_RECOGNIZED={shlex.quote(output_dac_recognized)} && "
        f"jasper_asound_render_template {shlex.quote(str(source))} {shlex.quote(str(dest))}"
    )
    result = run_bash(
        ["-c", script],
        timeout=5,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"render helper failed (rc={result.returncode}): {result.stderr}"
        )
    return dest.read_text(encoding="utf-8"), result.stderr


def _assert_no_empty_alsa_card(rendered: str) -> None:
    assert not re.search(r"(?m)^\s*card\s*$", rendered)
    assert not re.search(r"\bcard\s+}", rendered)


def _run_install_helper(
    helper_name: str,
    tmp_path: Path,
) -> subprocess.CompletedProcess[str]:
    env_dir = tmp_path / "etc"
    state_dir = tmp_path / "state"
    env_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(exist_ok=True)
    script = (
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
        f"ENV_DIR={shlex.quote(str(env_dir))} && "
        f"STATE_DIR={shlex.quote(str(state_dir))} && "
        f"{helper_name}"
    )
    return run_bash(
        ["-c", script],
        timeout=5,
    )


@pytest.mark.parametrize("helper,filename,defaults", [
    ("reconcile_aec_state", "usb_mic.env", {
        "JASPER_USB_MIC": "disabled", "JASPER_USB_MIC_LEG": "primary",
    }),
])
@pytest.mark.parametrize("existing", [False, True])
def test_install_env_seeds_preserve_saved_values(tmp_path, helper, filename, defaults, existing):
    state = tmp_path / "state"
    state.mkdir()
    target = state / filename
    key = next(iter(defaults))
    if existing:
        target.write_text(f"{key}=saved\n")
    stubs = r'''
systemctl() { :; }
/usr/local/sbin/jasper-aec-reconcile() { :; }
getent() { return 0; }
chgrp() { :; }
'''
    for _ in range(2):
        result = _run_install_helper(stubs + "\n" + helper, tmp_path)
        assert result.returncode == 0, result.stderr
        parsed = dict(line.split("=", 1) for line in target.read_text().splitlines())
        assert parsed == {**defaults, **({key: "saved"} if existing else {})}
        assert stat.S_IMODE(target.stat().st_mode) == 0o644


def _run_speaker_name_seed(
    tmp_path: Path,
    *,
    deploy_hostname: str | None = None,
    saved_hostname: str | None = None,
    os_hostname: str = "raspberrypi",
    fail_write: bool = False,
    fail_chmod: bool = False,
    publish_behavior: str = "normal",
) -> tuple[subprocess.CompletedProcess[str], Path]:
    env_dir = tmp_path / "etc"
    state_dir = tmp_path / "state"
    env_dir.mkdir(parents=True, exist_ok=True)
    if saved_hostname is not None:
        (env_dir / "jasper.env").write_text(
            f'JASPER_HOSTNAME="{saved_hostname}"\n',
            encoding="utf-8",
        )
    commands = [
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
        f"ENV_DIR={shlex.quote(str(env_dir))}",
        f"STATE_DIR={shlex.quote(str(state_dir))}",
        "unset JASPER_HOSTNAME JASPER_SYSTEM_PYTHON",
        f"hostname() {{ printf '%s\\n' {shlex.quote(os_hostname)}; }}",
    ]
    if deploy_hostname is not None:
        commands.append(f"export JASPER_HOSTNAME={shlex.quote(deploy_hostname)}")
    if fail_write:
        commands.append("printf() { builtin printf partial; return 1; }")
    if fail_chmod:
        commands.append(
            "chmod() { [[ \"$2\" == *'.speaker_name.env.seed.'* ]] "
            "&& return 1; command chmod \"$@\"; }"
        )
    if publish_behavior != "normal":
        # $2 is the destination: the race is set up before the real link(2) runs.
        publish_actions = {
            "wizard_file": (
                "builtin printf '%s' 'JASPER_SPEAKER_NAME=\"Wizard Save\"' > \"$2\""
            ),
            "directory": 'mkdir "$2"',
            "directory_symlink": (
                'mkdir "${2}.target"; ln -s "${2}.target" "$2"'
            ),
            "fail": "return 23",
        }
        action = publish_actions[publish_behavior]
        commands.append(
            "link() { "
            "if [[ \"$1\" == *'.speaker_name.env.seed.'* ]]; then "
            f"{action}; "
            "fi; "
            "command link \"$@\"; }"
        )
    commands.append("seed_speaker_name_env")
    result = run_bash(
        ["-c", " && ".join(commands)],
        timeout=5,
    )
    return result, state_dir / "speaker_name.env"


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("jts.local", 'JASPER_SPEAKER_NAME="JTS"\n'),
        ("jts4.local", 'JASPER_SPEAKER_NAME="JTS4"\n'),
        ("kitchen.local", 'JASPER_SPEAKER_NAME="Kitchen"\n'),
    ],
)
def test_fresh_speaker_name_seed_uses_deploy_hostname(
    tmp_path: Path,
    hostname: str,
    expected: str,
):
    result, state_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname=hostname,
    )
    assert result.returncode == 0, result.stderr
    assert state_file.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o644


def test_speaker_name_seed_falls_back_to_saved_then_os_hostname(tmp_path: Path):
    saved_result, saved_file = _run_speaker_name_seed(
        tmp_path / "saved",
        saved_hostname="den.local",
        os_hostname="ignored",
    )
    assert saved_result.returncode == 0, saved_result.stderr
    assert saved_file.read_text(encoding="utf-8") == (
        'JASPER_SPEAKER_NAME="Den"\n'
    )

    os_result, os_file = _run_speaker_name_seed(
        tmp_path / "os",
        os_hostname="workshop",
    )
    assert os_result.returncode == 0, os_result.stderr
    assert os_file.read_text(encoding="utf-8") == (
        'JASPER_SPEAKER_NAME="Workshop"\n'
    )


def test_speaker_name_seed_preserves_existing_file_byte_for_byte(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_file = state_dir / "speaker_name.env"
    original = b'# household formatting\n  JASPER_SPEAKER_NAME = "My Kitchen"'
    state_file.write_bytes(original)

    result, resolved = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts99.local",
    )
    assert result.returncode == 0, result.stderr
    assert resolved == state_file
    assert state_file.read_bytes() == original


def test_speaker_name_seed_write_failure_is_clean_and_retryable(tmp_path: Path):
    failed, state_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts4.local",
        fail_write=True,
    )
    assert failed.returncode != 0
    assert "ERROR: could not write fresh speaker name" in failed.stderr
    assert not state_file.exists()
    assert list(state_file.parent.glob(".speaker_name.env.seed.*")) == []

    retried, retry_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts4.local",
    )
    assert retried.returncode == 0, retried.stderr
    assert retry_file.read_text(encoding="utf-8") == (
        'JASPER_SPEAKER_NAME="JTS4"\n'
    )
    assert list(retry_file.parent.glob(".speaker_name.env.seed.*")) == []


def test_speaker_name_seed_does_not_clobber_concurrent_wizard_save(tmp_path: Path):
    result, state_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts4.local",
        publish_behavior="wizard_file",
    )
    assert result.returncode == 0, result.stderr
    assert state_file.read_bytes() == b'JASPER_SPEAKER_NAME="Wizard Save"'
    assert list(state_file.parent.glob(".speaker_name.env.seed.*")) == []


@pytest.mark.parametrize("publish_behavior", ["directory", "directory_symlink"])
def test_speaker_name_seed_directory_race_is_preserved_without_nested_link(
    tmp_path: Path,
    publish_behavior: str,
):
    result, state_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts4.local",
        publish_behavior=publish_behavior,
    )
    assert result.returncode == 0, result.stderr
    assert f"speaker name: preserving {state_file}" in result.stdout
    assert 'speaker name: "JTS4"' not in result.stdout
    assert list(state_file.parent.glob(".speaker_name.env.seed.*")) == []

    target_dir = (
        Path(f"{state_file}.target")
        if publish_behavior == "directory_symlink"
        else state_file
    )
    assert target_dir.is_dir()
    assert list(target_dir.iterdir()) == []
    assert state_file.is_symlink() is (publish_behavior == "directory_symlink")


def test_speaker_name_seed_chmod_failure_cleans_temp_and_fails(tmp_path: Path):
    result, state_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts4.local",
        fail_chmod=True,
    )
    assert result.returncode != 0
    assert "ERROR: could not set fresh speaker-name permissions" in result.stderr
    assert not state_file.exists()
    assert list(state_file.parent.glob(".speaker_name.env.seed.*")) == []


def test_speaker_name_seed_publish_failure_cleans_temp_and_fails(tmp_path: Path):
    result, state_file = _run_speaker_name_seed(
        tmp_path,
        deploy_hostname="jts4.local",
        publish_behavior="fail",
    )
    assert result.returncode != 0
    assert "ERROR: could not publish fresh speaker name" in result.stderr
    assert not state_file.exists()
    assert list(state_file.parent.glob(".speaker_name.env.seed.*")) == []


# Approximate /proc/meminfo values per Pi 5 variant; boards vary by ~5 MB.
_PI5_1GB_MEMTOTAL_KB = 1014768
_PI5_2GB_MEMTOTAL_KB = 2031264
_PI5_4GB_MEMTOTAL_KB = 4063920
_PI5_8GB_MEMTOTAL_KB = 8128464
_PI5_16GB_MEMTOTAL_KB = 16264848


@pytest.mark.parametrize(
    "memtotal_kb, expected",
    [
        # Unreadable MemTotal: awk yields 0.
        (0, 16384),
        (1024, 16384),
        (458_752, 16384),      # Pi Zero 2 W, 512 MB board: 2% is only ~9 MB
        (819_200, 16384),      # 2% lands exactly on the floor
        (_PI5_1GB_MEMTOTAL_KB, 20295),
        (_PI5_2GB_MEMTOTAL_KB, 40625),
        (_PI5_4GB_MEMTOTAL_KB, 81278),
        (_PI5_8GB_MEMTOTAL_KB, 162569),
        (8_192_050, 163841),  # awk's int(x + 0.5) rounds half up
        (13_000_000, 260000),
        (13_107_200, 262144),  # 2% lands exactly on the ceiling
        (_PI5_16GB_MEMTOTAL_KB, 262144),  # capped
    ],
)
def test_compute_min_free_kbytes_clamps_two_percent_between_16mb_and_256mb(
    memtotal_kb, expected
):
    """16 MB is what Raspberry Pi OS ships in /etc/sysctl.d/98-rpi.conf."""
    assert _compute_min_free_kbytes(memtotal_kb) == expected


@pytest.mark.parametrize(
    ("hints", "expected"),
    [
        pytest.param(
            "sysdefault:CARD=Apple\n"
            "    USB-C to 3.5mm Headphone Jack Adapter, USB Audio\n"
            "hw:CARD=Array,DEV=0\n"
            "    reSpeaker XVF3800 4-Mic Array, USB Audio\n"
            "    Direct hardware device without any conversions\n"
            "hw:CARD=Flex,DEV=0\n"
            "    ReSpeaker XVF3800 Flex, USB Audio\n",
            "Array",
            id="first_matching_description",
        ),
        pytest.param(
            "hw:CARD=Apple,DEV=0\n    USB Audio Device\n",
            "Fallback",
            id="no_match",
        ),
    ],
)
def test_detect_card_names_the_first_matching_hint_or_the_fallback(
    tmp_path, hints, expected
):
    arecord = tmp_path / "arecord"
    arecord.write_text(
        f"#!/bin/sh\n[ \"$1\" = -L ] || exit 1\ncat <<'EOF'\n{hints}EOF\n",
        encoding="utf-8",
    )
    arecord.chmod(0o755)
    result = run_bash(
        ["-c",
         f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
         f"detect_card {shlex.quote(str(arecord))} "
         "'xvf3800|respeaker.*(array|flex)|L16K6Ch' Fallback"],
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{expected}\n"


def test_ensure_state_dir_uses_voice_state_directory_mode(tmp_path):
    state_dir = tmp_path / "state"
    result = run_bash(
        [
            "-c",
            "source "
            + shlex.quote(str(_INSTALL_SH))
            + " >/dev/null && "
            + "STATE_DIR="
            + shlex.quote(str(state_dir))
            + " && ensure_state_dir",
        ],
        timeout=5,
    )

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o750


def test_ensure_state_dir_does_not_rechmod_an_existing_dir(tmp_path):
    """`install -d -m` re-chmods an existing dir: a widened 0770 STATE_DIR would go
    back to 0750."""
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o770)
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
    result = run_bash(
        [
            "-c",
            "source "
            + shlex.quote(str(_INSTALL_SH))
            + " >/dev/null && "
            + "STATE_DIR="
            + shlex.quote(str(state_dir))
            + " && ensure_state_dir",
        ],
        timeout=5,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert not calls.exists(), (
        "ensure_state_dir called `install -d` on an existing STATE_DIR: "
        f"{calls.read_text(encoding='utf-8') if calls.exists() else ''}"
    )


_SPAWN_COUNTING_STUBS = JASPER_GROUP_STUBS + r"""
hostname() { printf 'jts.local\n'; }
python3() { printf 'python3\n' >> "$SPAWNS"; command python3 "$@"; }
function /usr/bin/python3 {
    printf '/usr/bin/python3\n' >> "$SPAWNS"
    command /usr/bin/python3 "$@"
}
"""


def test_the_shared_state_pass_starts_two_interpreters(tmp_path):
    """ADR-0226 interpreter budget: the mode heal and the speaker-name read."""
    state_dir = tmp_path / "state"
    env_dir = tmp_path / "etc"
    env_dir.mkdir()
    spawns = tmp_path / "spawns"
    env = os.environ.copy()
    env["SPAWNS"] = str(spawns)
    env.pop("JASPER_HOSTNAME", None)
    env.pop("JASPER_SYSTEM_PYTHON", None)

    result = run_bash(
        [
            "-c",
            f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null\n"
            + f"STATE_DIR={shlex.quote(str(state_dir))}\n"
            + f"ENV_DIR={shlex.quote(str(env_dir))}\n"
            + _SPAWN_COUNTING_STUBS
            + "heal_shared_state_modes\n"
            + "seed_speaker_name_env\n",
        ],
        timeout=30,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert (state_dir / "speaker_name.env").exists()
    started = spawns.read_text(encoding="utf-8").split()
    assert started == ["/usr/bin/python3", "python3"], started


def test_persist_install_profile_does_not_rechmod_an_existing_state_dir(tmp_path):
    """The marker's parent is STATE_DIR: the same trap as `ensure_state_dir`."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_dir.chmod(0o770)  # mkdir(mode=...) is masked by umask; chmod isn't
    marker = state_dir / "install_profile"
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
    result = run_bash(
        [
            "-c",
            "source "
            + shlex.quote(str(_INSTALL_SH))
            + " >/dev/null && persist_install_profile full "
            + shlex.quote(str(marker)),
        ],
        timeout=5,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert not calls.exists(), (
        "persist_install_profile called `install -d` on an existing parent dir: "
        f"{calls.read_text(encoding='utf-8') if calls.exists() else ''}"
    )
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o770


_CHECKOUT_FILES = ("jasper/__init__.py", "README.md", "docs/guide.md")
_MANIFEST = (
    "[project]\n"
    'name = "jasper-speaker"\n'
    'version = "0.1.0"\n'
    'dependencies = ["jts-base-dep==1.0"]\n'
    "\n"
    "[project.optional-dependencies]\n"
    'streambox = ["jts-streambox-dep==1.0"]\n'
)
_LIVE_ENTRIES = ("jasper", "pyproject.toml")


def _run_install_jasper_on_a_streambox(
    tmp_path: Path,
    *,
    stubs: tuple[str, ...] = ("install",),
    state_dir_mode: int | None = None,
    env_file_text: str | None = None,
    epilogue: str = "",
    checkout: str | None = _MANIFEST,
    pip_rc: int = 0,
    failed_staged_entries: tuple[str, ...] = (),
    orphaned_done_tree: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Path]]:
    """Run `install_jasper streambox` against a scratch root.

    The `install` stub drops `-o root -g root`, which CI may not use. `checkout=None`
    leaves REPO_DIR empty: rsync fails and the run stops at dir-prep.
    `orphaned_done_tree` plants what a publish leaves when its delete is cut off. The
    function runs as its own statement, so errexit stays armed inside it; the EXIT trap
    is armed through `_call_if_defined`, as install_exit_cleanup does, so errexit is
    disarmed inside the recovery.
    """
    paths = {
        "state": tmp_path / "state",
        "env": tmp_path / "etc",
        "install": tmp_path / "opt/jasper",
        "repo": tmp_path / "repo",
        "calls": tmp_path / "stub.calls",
        "pip_calls": tmp_path / "pip.calls",
    }
    for key in ("state", "env", "repo"):
        paths[key].mkdir()
    if state_dir_mode is not None:
        # mkdir(mode=...) is masked by umask; chmod isn't.
        paths["state"].chmod(state_dir_mode)
    venv_bin = paths["install"] / ".venv/bin"
    venv_bin.mkdir(parents=True)
    pip = venv_bin / "pip"
    pip.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$*" >> "$JTS_PIP_CALLS"\n'
        f'case "$*" in *" -r "*) exit {pip_rc} ;; esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    pip.chmod(0o755)
    if env_file_text is not None:
        env_file = paths["env"] / "jasper.env"
        env_file.write_text(env_file_text, encoding="utf-8")
        env_file.chmod(0o600)
    (venv_bin / "python").symlink_to(sys.executable)
    if orphaned_done_tree:
        truncated = paths["install"] / ".staging.done/jasper.prev"
        truncated.mkdir(parents=True)
        (truncated / "__init__.py").write_text("old\n", encoding="utf-8")
    if checkout is not None:
        for name in _CHECKOUT_FILES:
            source = paths["repo"] / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("new_source\n", encoding="utf-8")
        (paths["repo"] / "pyproject.toml").write_text(checkout, encoding="utf-8")
        (paths["repo"] / "deploy").mkdir()
        (paths["repo"] / "deploy/.requirements-streambox.txt").write_text(
            "jts-base-dep==1.0 --hash=sha256:00\n", encoding="utf-8"
        )
        # The live tree that this deploy replaces, with a file the checkout dropped.
        for name in ("jasper/__init__.py", "pyproject.toml", "jasper/sentinel.py"):
            live = paths["install"] / name
            live.parent.mkdir(parents=True, exist_ok=True)
            live.write_text("old\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in stubs:
        stub = bin_dir / name
        body = 'printf \'%s\\n\' "$*" >> "$JTS_STUB_CALLS"\nexit 0\n'
        if name == "install":
            body = (
                'printf \'%s\\n\' "$*" >> "$JTS_STUB_CALLS"\n'
                "args=()\n"
                'while [[ $# -gt 0 ]]; do\n'
                '    case "$1" in\n'
                "        -o|-g) shift 2 ;;\n"
                '        *) args+=("$1"); shift ;;\n'
                "    esac\n"
                "done\n"
                f'exec {shutil.which("install")} "${{args[@]}}"\n'
            )
        stub.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        stub.chmod(0o755)
    if failed_staged_entries:
        stub = bin_dir / "mv"
        sources = "|".join(
            shlex.quote(str(paths["install"] / ".staging" / name))
            for name in failed_staged_entries
        )
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'case "$1" in {sources}) exit 1 ;; esac\n'
            f'exec {shutil.which("mv")} "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    env = os.environ.copy()
    env["LC_ALL"] = "C"  # publish glob order defines the early/late failure cases
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["JTS_STUB_CALLS"] = str(paths["calls"])
    env["JTS_PIP_CALLS"] = str(paths["pip_calls"])
    env["JASPER_HOSTNAME"] = "jts.local"
    staging = paths["install"] / ".staging"
    steps = [
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
        f"REPO_DIR={shlex.quote(str(paths['repo']))}",
        f"STATE_DIR={shlex.quote(str(paths['state']))}",
        f"ENV_DIR={shlex.quote(str(paths['env']))}",
        f"INSTALL_DIR={shlex.quote(str(paths['install']))}",
        # `-m venv` would put a real pip over the stub.
        'python3() { case "$2" in'
        ' venv) mkdir -p "$3/lib/python3.13/site-packages" ;;'
        ' *) command python3 "$@" ;; esac; }',
        "ensure_secrets_dir() { :; }; ensure_intsecrets_dir() { :; }",
        "trap '_call_if_defined remove_staged_install_tree' EXIT",
    ]
    run = "install_jasper streambox >/dev/null"
    if epilogue:
        run = f'{run}; rc=$?; {epilogue}; exit "$rc"'
    result = run_bash(
        ["-c", " && ".join(steps) + "\n" + run],
        timeout=60,
        env=env,
    )
    paths["staging"] = staging
    return result, paths


def test_install_jasper_does_not_rechmod_an_existing_state_dir(tmp_path):
    """An existing 0770 STATE_DIR must not go back to 0750 on a streambox install."""
    result, paths = _run_install_jasper_on_a_streambox(
        tmp_path, state_dir_mode=0o770, checkout=None
    )

    # rsync is real here and fails past dir-prep.
    assert result.returncode != 0

    assert stat.S_IMODE(paths["state"].stat().st_mode) == 0o770
    call_lines = (
        paths["calls"].read_text(encoding="utf-8").splitlines()
        if paths["calls"].exists()
        else []
    )
    assert all(line.split()[-1] != str(paths["state"]) for line in call_lines), (
        "install_jasper called `install -d` directly on STATE_DIR: "
        f"{call_lines}"
    )


@pytest.mark.parametrize("profile", ["full", "streambox"])
def test_runtime_install_keeps_shared_env_readable_during_upgrade(tmp_path, profile):
    env_dir = tmp_path / "etc"
    env_dir.mkdir(mode=0o755)
    env_file = env_dir / "jasper.env"
    env_file.write_text("JASPER_HOSTNAME=jts.local\n")
    env_file.chmod(0o640)
    script = f"""
set -eu
source {shlex.quote(str(_INSTALL_LIB_DIR / 'python-runtime.sh'))}
ENV_DIR={shlex.quote(str(env_dir))}
INSTALL_DIR={shlex.quote(str(tmp_path / 'install'))}
ensure_state_dir() {{ :; }}
install() {{
    command install "$@"
    if [[ "${{!#}}" == "$ENV_DIR" ]]; then exit 23; fi
}}
install_jasper {profile}
"""
    result = run_bash(["-c", script], timeout=5)
    assert result.returncode == 23
    assert stat.S_IMODE(env_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640


def test_streambox_env_refresh_writes_the_profile_through_the_shared_lib(tmp_path):
    """systemd reads jasper.env through EnvironmentFile=, so the key must never be
    absent from it."""
    result, paths = _run_install_jasper_on_a_streambox(
        tmp_path,
        env_file_text="JASPER_HOSTNAME=jts.local\nJASPER_INSTALL_PROFILE=full\n",
        epilogue=(
            'source "$ENV_DIR/jasper.env" && '
            'printf "%s|%s" "$JASPER_INSTALL_PROFILE" "$JASPER_HOSTNAME"'
        ),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "streambox|jts.local"
    env_file = paths["env"] / "jasper.env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640
    assert not list(paths["env"].glob(".JASPER_INSTALL_PROFILE.*"))


@pytest.mark.skipif(shutil.which("rsync") is None, reason="requires rsync")
@pytest.mark.parametrize(
    "scenario",
    ["published", "orphaned_done_tree", "dependency_install_fails",
     "publish_interrupted_early",
     "publish_interrupted_late", "repair_fails"],
)
def test_the_live_source_tree_changes_only_on_a_finished_install(
    tmp_path: Path, scenario: str
):
    """No half-replaced `jasper/`, no new source on old dependencies (#4123)."""
    result, paths = _run_install_jasper_on_a_streambox(
        tmp_path,
        pip_rc=1 if scenario == "dependency_install_fails" else 0,
        failed_staged_entries={
            "publish_interrupted_early": ("jasper",),
            "publish_interrupted_late": ("pyproject.toml",),
            "repair_fails": ("jasper", "jasper.prev"),
        }.get(scenario, ()),
        orphaned_done_tree=scenario == "orphaned_done_tree",
    )
    install_dir = paths["install"]
    pip_calls = (
        paths["pip_calls"].read_text(encoding="utf-8")
        if paths["pip_calls"].exists()
        else ""
    )
    requirements = paths["repo"] / "deploy/.requirements-streambox.txt"
    editable = f"--no-deps --no-build-isolation -e {install_dir}[streambox]"
    staged_requirements = (
        f"--require-hashes --no-deps --no-build-isolation -r {requirements}"
    )

    if scenario in ("published", "orphaned_done_tree"):
        assert result.returncode == 0, result.stdout + result.stderr
        tools = pip_calls.split("install --upgrade ")[1].splitlines()[0].split()
        assert all("==" in tool for tool in tools), tools
        assert f"install {staged_requirements}" in pip_calls
        assert f"install {editable}" in pip_calls
        assert {p.name for p in install_dir.iterdir()} == {".venv", *_LIVE_ENTRIES}
        assert install_dir.joinpath("jasper/__init__.py").read_text(
            encoding="utf-8"
        ) == "new_source\n"
        # A rename onto a live directory would nest inside it. The truncated copy that a
        # cut-off delete leaves is dropped, not restored over the published tree.
        assert not install_dir.joinpath("jasper/jasper").exists()
        assert not install_dir.joinpath("jasper/sentinel.py").exists()
        assert not paths["staging"].exists()
        assert not install_dir.joinpath(".staging.done").exists()
        return

    assert result.returncode != 0, result.stdout + result.stderr
    assert f"install {editable}" not in pip_calls
    if scenario == "repair_fails":
        # A restore that cannot run must not reach the `rm -rf`: the moved-aside copy is
        # the only one.
        parked = {p.name[: -len(".prev")] for p in paths["staging"].glob("*.prev")}
        assert parked
        assert set(_LIVE_ENTRIES) <= parked | {p.name for p in install_dir.iterdir()}
        return

    assert not paths["staging"].exists()
    for name in ("jasper/__init__.py", "pyproject.toml", "jasper/sentinel.py"):
        assert install_dir.joinpath(name).read_text(encoding="utf-8") == "old\n"


@pytest.mark.skipif(shutil.which("rsync") is None, reason="requires rsync")
@pytest.mark.parametrize("profile", ["full", "streambox"])
def test_a_deleted_package_leaves_no_directory_in_the_staged_tree(
    tmp_path: Path, profile: str
):
    """A deleted package's directory stays in the checkout while it holds
    `__pycache__`; once installed, it imports as a namespace package."""
    repo, install_dir = tmp_path / "repo", tmp_path / "opt/jasper"
    (repo / "jasper/gone_empty").mkdir(parents=True)
    for stale in ("jasper/gone_cached", "jasper/live/gone_sub"):
        cached = repo / stale / "__pycache__"
        cached.mkdir(parents=True)
        cached.joinpath("mod.cpython-313.pyc").write_bytes(b"pyc")
    (repo / "jasper/live/__init__.py").write_text("live\n", encoding="utf-8")
    skill = repo / "jasper/skills/tool/manifest.json"
    skill.parent.mkdir(parents=True)
    skill.write_text("{}\n", encoding="utf-8")
    pip = install_dir / ".venv/bin/pip"
    pip.parent.mkdir(parents=True)
    pip.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    pip.chmod(0o755)
    # Stop right after the copy, before the publish.
    script = f"""
source {shlex.quote(str(_INSTALL_LIB_DIR / 'python-runtime.sh'))}
REPO_DIR={shlex.quote(str(repo))}
INSTALL_DIR={shlex.quote(str(install_dir))}
ENV_DIR={shlex.quote(str(tmp_path / 'etc'))}
STATE_DIR={shlex.quote(str(tmp_path / 'state'))}
ensure_state_dir() {{ :; }}; ensure_secrets_dir() {{ :; }}
ensure_intsecrets_dir() {{ :; }}; remove_staged_install_tree() {{ :; }}
install() {{ command install -d "${{@: -1}}"; }}
install_staged_dependencies() {{ exit 23; }}
install_jasper {profile}
"""
    result = run_bash(["-c", script], timeout=30)

    assert result.returncode == 23, result.stdout + result.stderr
    staged = install_dir / ".staging"
    dirs = {
        str(d.relative_to(staged)) for d in staged.joinpath("jasper").rglob("*")
        if d.is_dir()
    }
    assert dirs == {
        "jasper/live", "jasper/live/__pycache__", "jasper/skills", "jasper/skills/tool",
    }


def test_a_failed_publish_rename_never_deletes_the_staging_tree(tmp_path: Path):
    """`_call_if_defined` disarms errexit in the EXIT trap, so the renames must
    return on failure."""
    install_dir = tmp_path / "opt/jasper"
    staging = install_dir / ".staging"
    (staging / "jasper").mkdir(parents=True)
    (install_dir / "jasper").mkdir()
    (install_dir / "jasper/__init__.py").write_text("old\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mv").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    (bin_dir / "mv").chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"

    result = run_bash(
        [
            "-c",
            " && ".join(
                [
                    f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
                    "set +e",
                    f"INSTALL_DIR={shlex.quote(str(install_dir))}",
                    "publish_staged_install_tree",
                ]
            ),
        ],
        timeout=30,
        env=env,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert staging.joinpath("jasper").exists()
    assert install_dir.joinpath("jasper/__init__.py").read_text(
        encoding="utf-8"
    ) == "old\n"


def test_a_cut_off_publish_delete_cannot_roll_back_over_the_published_tree(
    tmp_path: Path,
):
    """A delete cut off by SIGKILL or power loss must leave no `.prev` where the next
    deploy's rollback looks for one."""
    install_dir = tmp_path / "opt/jasper"
    staging = install_dir / ".staging"
    (staging / "jasper").mkdir(parents=True)
    (staging / "jasper/__init__.py").write_text("new\n", encoding="utf-8")
    (install_dir / "jasper").mkdir()
    (install_dir / "jasper/__init__.py").write_text("old\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # The shape a SIGKILL leaves behind: nothing removed.
    (bin_dir / "rm").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (bin_dir / "rm").chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"

    result = run_bash(
        [
            "-c",
            " && ".join(
                [
                    f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
                    f"INSTALL_DIR={shlex.quote(str(install_dir))}",
                    "publish_staged_install_tree",
                    "stage_install_tree",  # the next deploy's first move
                ]
            ),
        ],
        timeout=30,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert install_dir.joinpath("jasper/__init__.py").read_text(
        encoding="utf-8"
    ) == "new\n"


def test_a_failed_restore_still_recovers_the_other_parked_entries(
    tmp_path: Path,
):
    """One failed restore must not strand the entries after it (ADR-0252 rule 5)."""
    install_dir = tmp_path / "opt/jasper"
    staging = install_dir / ".staging"
    staging.mkdir(parents=True)
    for name in ("aaa", "mmm", "zzz"):
        prev = staging / f"{name}.prev"
        prev.mkdir()
        (prev / "marker").write_text(f"old-{name}\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mv").write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in *mmm.prev*) exit 1 ;; esac\n'
        f'exec {shutil.which("mv")} "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "mv").chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"

    result = run_bash(
        [
            "-c",
            " && ".join(
                [
                    f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
                    "set +e",
                    f"INSTALL_DIR={shlex.quote(str(install_dir))}",
                    "remove_staged_install_tree",
                ]
            ),
        ],
        timeout=30,
        env=env,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert staging.joinpath("mmm.prev/marker").exists()
    assert not install_dir.joinpath("mmm").exists()
    assert install_dir.joinpath("aaa/marker").read_text(
        encoding="utf-8"
    ) == "old-aaa\n"
    assert install_dir.joinpath("zzz/marker").read_text(
        encoding="utf-8"
    ) == "old-zzz\n"
    assert not staging.joinpath("aaa.prev").exists()
    assert not staging.joinpath("zzz.prev").exists()
    assert staging.exists()


def test_jasper_env_template_assigns_only_what_the_install_rewrites():
    """The first install freezes every assignment, and it then outranks the code
    default, the mic registry and the wizards."""
    assert set(parse_env_file(REPO_ROOT / ".env.example")) == {
        "JASPER_HOSTNAME", "JASPER_MIC_DEVICE", "JASPER_AEC_MIC_DEVICE",
    }


_SYSTEMD_UNITS_LIB = _INSTALL_LIB_DIR / "systemd-units.sh"
_BUILD_SANDBOX_LIB = _INSTALL_LIB_DIR / "build-sandbox.sh"


def test_an_installed_file_is_old_or_new_after_a_kill_before_the_rename(tmp_path):
    """systemd reads a zero-length unit as masked (#6462). systemd, udev and nginx
    must skip the staged name."""
    source = tmp_path / "new.service"
    source.write_text("new generation\n", encoding="utf-8")
    destination_dir = tmp_path / "systemd"
    destination_dir.mkdir()
    destination = destination_dir / "jasper-x.service"
    destination.write_text("old generation\n", encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "mv").write_text('#!/usr/bin/env bash\nkill -KILL "$PPID"\n', encoding="utf-8")
    (bindir / "mv").chmod(0o755)
    write = (
        f"source {shlex.quote(str(_SYSTEMD_UNITS_LIB))}; "
        f"install_file_atomic -m 0640 {shlex.quote(str(source))} "
        f"{shlex.quote(str(destination))}"
    )

    killed = run_bash(["-c", f"export PATH={shlex.quote(str(bindir))}:$PATH; {write}"], timeout=15)

    assert killed.returncode != 0
    assert destination.read_text(encoding="utf-8") == "old generation\n"
    [leftover] = [p for p in destination_dir.iterdir() if p != destination]
    assert leftover.name.startswith(".")
    assert not leftover.name.endswith((".service", ".conf", ".rules"))

    done = run_bash(["-c", write], timeout=15)

    assert done.returncode == 0, done.stderr
    assert destination.read_text(encoding="utf-8") == "new generation\n"
    assert destination.stat().st_mode & 0o777 == 0o640
    assert list(destination_dir.iterdir()) == [destination]


_RUST_DAEMON_SITE = """
FANIN_BIN="$ROOT/opt/jasper/bin/jasper-fanin"
low_memory_host() { return 1; }
chown() { :; }
stage_rust_crate() { :; }
run_contained_build() {
    mkdir -p "$cache_dir/target/release"
    printf 'new\\n' > "$cache_dir/target/release/$name"
    chmod 0755 "$cache_dir/target/release/$name"
}
build_install_rust_daemon jasper-fanin "$ROOT/cache"
"""
_RING_IOPLUG_SITE = """
chown() { :; }
rsync() { :; }
run_contained_build() { printf 'new\\n' > "$cache_dir/$JTS_RING_IOPLUG_SO"; }
build_install_jts_ring_ioplug
"""
_RING_CONF_SITE = """
mkdir -p "$ROOT/etc/alsa/conf.d"
systemd-tmpfiles() { :; }
install_jts_ring_conf_assets
"""
_ALSA_SITE = """
ENV_DIR="$ROOT/etc/jasper"
STATE_DIR="$ROOT/var/lib/jasper"
rmmod() { :; }
modprobe() { :; }
_set_reboot_required_reason() { :; }
select_audio_hardware_roles() { :; }
jasper_asound_render_template() { :; }
install_alsa
"""


_CAMILLA_SITE = """
source "$REPO_DIR/deploy/lib/install/deps.sh"
CAMILLA_DIR="$ROOT/opt/camilladsp"
CAMILLA_CONF="$ROOT/etc/camilladsp"
CAMILLA_CONFIGS_DIR="$ROOT/var/lib/camilladsp/configs"
CAMILLA_VERSION=v0 CAMILLA_TARBALL=c.tar.gz CAMILLA_URL=unused CAMILLA_SHA256=0
ensure_state_dir() { :; }
curl() { : > "${@: -2:1}"; }
sha256sum() { if [[ "$*" == "-c -" ]]; then cat > /dev/null; else command sha256sum; fi; }
tar() { printf 'new\\n' > "${@: -2:1}/camilladsp"; }
install_camilladsp
"""
_AUDIO_PATH_SITES = [
    ("rust-daemons.sh", _RUST_DAEMON_SITE, "opt/jasper/bin/jasper-fanin", 0o755),
    ("ring-platform.sh", _RING_IOPLUG_SITE, "plugins/libasound_module_pcm_jts_ring.so", 0o644),
    ("ring-platform.sh", _RING_CONF_SITE, "etc/alsa/conf.d/60-jts-ring.conf", 0o644),
    ("ring-platform.sh", _RING_CONF_SITE, "etc/alsa/conf.d/62-jts-ring-grouping.conf", 0o644),
    ("ring-platform.sh", _RING_CONF_SITE, "etc/alsa/conf.d/63-jts-ring-dac-content.conf", 0o644),
    ("ring-platform.sh", _RING_CONF_SITE, "etc/tmpfiles.d/jts-ring.conf", 0o644),
    ("ring-platform.sh", _RING_CONF_SITE, "etc/tmpfiles.d/jts-volume.conf", 0o644),
    ("alsa.sh", _ALSA_SITE, "etc/modules-load.d/snd-aloop.conf", 0o644),
    ("alsa.sh", _ALSA_SITE, "etc/modprobe.d/snd-aloop.conf", 0o644),
    ("alsa.sh", _ALSA_SITE, "etc/jasper/asoundrc.jasper.source", 0o644),
    ("alsa.sh", _ALSA_SITE, "var/lib/jasper-asound/asound.conf", 0o644),
    ("dsp-runtime.sh", _CAMILLA_SITE, "opt/camilladsp/camilladsp", 0o755),
]


@pytest.mark.parametrize(
    ("lib", "site", "destination", "mode"),
    _AUDIO_PATH_SITES,
    ids=[row[2] for row in _AUDIO_PATH_SITES],
)
def test_an_audio_path_file_is_old_or_new_and_lands_at_its_mode(
    tmp_path, lib, site, destination, mode
):
    """#6462: the audio path starts from these files; non-root renderers read them."""
    root = tmp_path / "root"
    target = root / destination
    for directory in (target.parent, root / "usr/local/sbin"):
        directory.mkdir(parents=True, exist_ok=True)
    target.write_text("old generation\n", encoding="utf-8")
    target.chmod(0o600)
    text = re.sub(
        "/(etc|usr/local|var)/",
        lambda m: f"{root}{m.group(0)}",
        (_INSTALL_LIB_DIR / lib).read_text(encoding="utf-8"),
    )
    rooted_lib = tmp_path / lib
    rooted_lib.write_text(text, encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fault = tmp_path / "fault"
    stubs = {
        "install": (
            'args=(); while (( $# )); do\n'
            '  case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac\n'
            f'done; exec {shlex.quote(shutil.which("install") or "/usr/bin/install")} "${{args[@]}}"\n'
        ),
        "mv": (
            f'if [[ -n "${{JTS_FAIL_RENAME:-}}" && "${{!#}}" == {shlex.quote(str(target))} ]]; then\n'
            f'  : > {shlex.quote(str(fault))}; exit 1\nfi\n'
            f'exec {shlex.quote(shutil.which("mv") or "/bin/mv")} "$@"\n'
        ),
    }
    for name, body in stubs.items():
        (bindir / name).write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
        (bindir / name).chmod(0o755)
    script = (
        f"set -euo pipefail\nexport PATH={shlex.quote(str(bindir))}:$PATH\n"
        f"ROOT={shlex.quote(str(root))}\nREPO_DIR={shlex.quote(str(REPO_ROOT))}\n"
        f"export JTS_RING_ALSA_PLUGIN_DIR=\"$ROOT/plugins\"\n"
        f"export JTS_RING_IOPLUG_PROVENANCE=\"$ROOT/provenance\"\n"
        f"SYSTEMD_DIR=\"$ROOT/systemd\"\nBUILD_USER=nobody\n"
        f"source {shlex.quote(str(_SYSTEMD_UNITS_LIB))}\n"
        f"source {shlex.quote(str(_BUILD_SANDBOX_LIB))}\n"
        f"source {shlex.quote(str(rooted_lib))}\n{site}"
    )

    failed = run_bash(["-c", f"export JTS_FAIL_RENAME=1\n{script}"], timeout=30)

    assert failed.returncode != 0
    assert fault.exists(), failed.stderr
    assert target.read_text(encoding="utf-8") == "old generation\n"
    assert target.stat().st_mode & 0o777 == 0o600
    assert not [p.name for p in target.parent.iterdir() if p.name.startswith(".")]

    # Later steps may stop the run; only this destination is judged.
    run_bash(["-c", script], timeout=30)

    assert target.read_text(encoding="utf-8") != "old generation\n"
    assert target.stat().st_mode & 0o777 == mode


@pytest.mark.parametrize(
    ("stamp", "reports", "fetches"),
    [
        ("0", "v1", False),
        ("9", "v0", True),
        # A binary with no stamp file.
        (None, "v0", False),
        (None, "v1", True),
    ],
)
def test_a_changed_pin_replaces_an_installed_binary(tmp_path, stamp, reports, fetches):
    camilla = tmp_path / "opt/camilladsp/camilladsp"
    camilla.parent.mkdir(parents=True)
    # Only render_flat_cutover_configs writes it: the muted output of a mono layout.
    graph = tmp_path / "etc/camilladsp/outputd-cutover.yml"
    graph.parent.mkdir(parents=True)
    graph.write_text("rendered\n", encoding="utf-8")
    camilla.write_text(f"#!/bin/sh\necho CamillaDSP {reports}\n", encoding="utf-8")
    camilla.chmod(0o755)
    stamped = f"stamp_artifact {shlex.quote(str(camilla))} {stamp}\n" if stamp else ""
    fetched = tmp_path / "fetched"
    script = (
        f"set -euo pipefail\nROOT={shlex.quote(str(tmp_path))}\nREPO_DIR={shlex.quote(str(REPO_ROOT))}\n"
        f"SYSTEMD_DIR=\"$ROOT/systemd\"\nsource {shlex.quote(str(_SYSTEMD_UNITS_LIB))}\n"
        f"source {shlex.quote(str(_BUILD_SANDBOX_LIB))}\n"
        f"source {shlex.quote(str(_INSTALL_LIB_DIR / 'dsp-runtime.sh'))}\n{stamped}"
        'install() { [[ "$1" == -d ]] || cp -- "${@: -2}"; }\n'
        + _CAMILLA_SITE.replace("curl() {", f"curl() {{ : > {shlex.quote(str(fetched))};")
    )

    result = run_bash(["-c", script], timeout=30)

    assert result.returncode == 0, result.stderr
    assert graph.read_text(encoding="utf-8") == "rendered\n"
    assert fetched.exists() is fetches
    assert (camilla.read_text(encoding="utf-8") == "new\n") is fetches
    assert Path(f"{camilla}.jts-key").read_text(encoding="utf-8").split()[0] == "0"


def test_outputd_readiness_restart_clears_prior_attempts_or_refuses(tmp_path):
    """A failed counter reset must not spend another start attempt."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "systemctl.log"
    fail_reset = tmp_path / "fail-reset"
    systemctl = bindir / "systemctl"
    systemctl.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(calls))}\n'
        f'if [[ "$1" == "reset-failed" && -e {shlex.quote(str(fail_reset))} ]]; then exit 1; fi\n',
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    result = run_bash(
        [
            "-c",
            f"export PATH={shlex.quote(str(bindir))}:$PATH; "
            f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null; "
            "_restart_outputd_for_readiness; "
            f"touch {shlex.quote(str(fail_reset))}; "
            "if _restart_outputd_for_readiness; then exit 10; fi",
        ],
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "reset-failed jasper-outputd.service",
        "restart jasper-outputd.service",
        "reset-failed jasper-outputd.service",
    ]


def test_mask_distro_background_units_masks_present_timers_only(tmp_path):
    """`mask --now` on an absent unit would fail the install."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "systemctl.log"
    present = "apt-daily.timer\napt-daily-upgrade.timer\nman-db.timer\n"
    stub = bindir / "systemctl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'if [[ "$1" == "list-unit-files" ]]; then printf %s {shlex.quote(present)};'
        " exit 0; fi\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(log))}\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    cloud_dir = tmp_path / "cloud"
    cloud_dir.mkdir()

    result = run_bash(
        [
            "-c",
            f"export PATH={shlex.quote(str(bindir))}:$PATH && "
            f"source {_SYSTEMD_UNITS_LIB} >/dev/null 2>&1 && "
            "mask_distro_background_units",
        ],
        timeout=15,
        env={**os.environ, "JTS_CLOUD_INIT_DIR": str(cloud_dir)},
    )

    assert result.returncode == 0, result.stderr
    assert (cloud_dir / "cloud-init.disabled").exists()
    calls = log.read_text(encoding="utf-8").splitlines()
    masked = [line.split()[-1] for line in calls if line.startswith("mask ")]
    assert masked == [
        "apt-daily.timer",
        "apt-daily-upgrade.timer",
        "man-db.timer",
    ]
    reset = [
        line.split()[-1] for line in calls if line.startswith("reset-failed ")
    ]
    assert reset == masked


def _run_tune_nginx_worker_processes(conf: Path) -> None:
    result = run_bash(
        [
            "-c",
            f"source {_INSTALL_SH} >/dev/null 2>&1; tune_nginx_worker_processes",
        ],
        timeout=15,
        env={**os.environ, "JTS_NGINX_MAIN_CONF": str(conf)},
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "packaged",
    [
        "user www-data;\nworker_processes auto;\npid /run/nginx.pid;\n",
        "worker_processes 4;  # tuned\nevents { worker_connections 768; }\n",
        "user www-data;\nevents { worker_connections 768; }\n",
        "worker_processes 1;\n",
    ],
)
def test_tune_nginx_worker_processes_pins_one_worker(tmp_path, packaged):
    """nginx rejects a second worker_processes directive as a duplicate."""
    conf = tmp_path / "nginx.conf"
    conf.write_text(packaged, encoding="utf-8")
    _run_tune_nginx_worker_processes(conf)
    once = conf.read_text(encoding="utf-8")
    _run_tune_nginx_worker_processes(conf)
    assert conf.read_text(encoding="utf-8") == once

    directives = [
        line.strip()
        for line in once.splitlines()
        if re.match(r"^\s*worker_processes\s", line)
    ]
    assert len(directives) == 1
    assert directives[0].startswith("worker_processes 1;")


def _run_install_nginx_site_conf(
    tmp_path: Path, root: Path, src: Path, nginx_t_rc: int
) -> subprocess.CompletedProcess[str]:
    """Run install_nginx_site_conf against a throwaway nginx root; the caller picks
    the `nginx -t` code."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, rc in (("nginx", nginx_t_rc), ("systemctl", 0)):
        stub = bin_dir / name
        stub.write_text(f"#!/usr/bin/env bash\nexit {rc}\n", encoding="utf-8")
        stub.chmod(0o755)
    script = "\n".join(
        [
            f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
            "install_nginx_site_conf "
            f"{shlex.quote(str(src))} {shlex.quote(str(root))}",
        ]
    )
    return run_bash(
        ["-c", script],
        timeout=15,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )


_PRIOR_CONF = "server { listen 80; }\n"
_PRIOR_SNIPPET = "proxy_set_header X-Prior 1;\n"
_NEW_CONF = "server { listen 81; }\n"


@pytest.mark.parametrize(
    "nginx_t_rc,prior",
    [(1, _PRIOR_CONF), (1, None), (0, _PRIOR_CONF)],
)
def test_install_nginx_site_conf_never_leaves_a_rejected_conf_live(
    tmp_path, nginx_t_rc, prior
):
    """The running nginx keeps the last good config in memory, so a rejected file on
    disk bites on its next Restart=always bounce and takes the management pages down."""
    root = tmp_path / "etc" / "nginx"
    dest = root / "sites-enabled" / "jasper.conf"
    sources = {
        path.name: path
        for path in sorted((REPO_ROOT / "deploy" / "nginx").glob("*.conf"))
    }
    assert sources, "deploy/nginx/ holds the site conf's snippets"
    snippets = {name: root / "snippets" / name for name in sources}
    dest.parent.mkdir(parents=True)
    if prior is not None:
        dest.write_text(prior, encoding="utf-8")
        for path in snippets.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_PRIOR_SNIPPET, encoding="utf-8")
    src = tmp_path / "site.conf"
    src.write_text(_NEW_CONF, encoding="utf-8")

    result = _run_install_nginx_site_conf(tmp_path, root, src, nginx_t_rc)

    assert result.returncode == (1 if nginx_t_rc else 0), result.stderr
    live = {name: path for name, path in snippets.items() if path.exists()}
    if nginx_t_rc:
        assert "event=install.nginx_conf_rejected" in result.stderr
        if prior is None:
            assert not dest.exists()
            assert live == {}
        else:
            assert dest.read_text(encoding="utf-8") == prior
            assert {
                name: path.read_text(encoding="utf-8") for name, path in live.items()
            } == dict.fromkeys(snippets, _PRIOR_SNIPPET)
    else:
        assert dest.read_text(encoding="utf-8") == _NEW_CONF
        assert {
            name: path.read_text(encoding="utf-8") for name, path in live.items()
        } == {
            name: path.read_text(encoding="utf-8") for name, path in sources.items()
        }
    assert not (root / ".jasper-site-prev").exists()


def test_install_nginx_site_aborts_before_touching_the_live_conf(tmp_path):
    """The stubs keep this off the host's real /etc/nginx."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "install.calls"
    for name, body in (
        ("install", f"printf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"),
        ("nginx", ""),
        ("systemctl", ""),
        ("rm", ""),
        ("cp", ""),
    ):
        stub = bin_dir / name
        stub.write_text(f"#!/usr/bin/env bash\n{body}exit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    script = "\n".join(
        [
            f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
            "install_management_static_assets() { return 1; }",
            "install_nginx_site",
        ]
    )

    result = run_bash(
        ["-c", script],
        timeout=15,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "JTS_NGINX_MAIN_CONF": str(tmp_path / "absent-nginx.conf"),
        },
    )

    assert result.returncode != 0
    assert not calls.exists(), calls.read_text(encoding="utf-8")


def _run_reconcile_headless_boot_config(cfg_path: Path) -> None:
    result = run_bash(
        [
            "-c",
            f"source {_INSTALL_SH} >/dev/null 2>&1; "
            "reconcile_headless_boot_config",
        ],
        timeout=15,
        env={
            **os.environ,
            "JTS_BOOT_CONFIG_FILE": str(cfg_path),
            "JTS_REBOOT_REQUIRED_MARKER": str(cfg_path.with_name("reboot_required")),
        },
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "stock",
    [
        "[all]\ndtparam=audio=on\ndtoverlay=vc4-kms-v3d\nmax_framebuffers=2\n",
        "dtoverlay=vc4-kms-v3d,cma-256\ngpu_mem=64\n[pi5]\ngpu_mem=128\n",
        "dtparam=audio  # bare form means on\ngpu_mem_512=64\n",
        "dtparam=audio=on # codec\ndtoverlay=vc4-kms-v3d  # display\n",
        "arm_64bit=1\nusb_max_current_enable=0\n",
        "arm_64bit=1",
    ],
)
def test_reconcile_headless_boot_config_owns_directives_and_is_idempotent(
    tmp_path, stock
):
    """A bare ``dtoverlay=`` must precede ``dtparam=audio=off``: else the firmware
    offers the parameter to the last overlay, not the base DTB."""
    cfg = tmp_path / "config.txt"
    cfg.write_text(stock, encoding="utf-8")
    _run_reconcile_headless_boot_config(cfg)
    once = cfg.read_text(encoding="utf-8")
    _run_reconcile_headless_boot_config(cfg)
    assert cfg.read_text(encoding="utf-8") == once

    lines = [line.strip() for line in once.splitlines()]
    assert lines.count("gpu_mem=16") == 1
    assert [line for line in lines if line.startswith("usb_max_current_enable=")] == [
        "usb_max_current_enable=1"
    ]
    assert lines.count("dtparam=audio=off") == 1
    assert lines.count("dtoverlay=") == 1
    assert lines.index("dtoverlay=") == lines.index("dtparam=audio=off") - 1
    assert not [line for line in lines if line.startswith("dtparam=audio=on")]
    assert not [
        line
        for line in lines
        if line.startswith("gpu_mem") and line != "gpu_mem=16"
    ]
    assert not [line for line in lines if line.startswith("dtparam=audio")][1:]
    vc4 = [line for line in lines if line.startswith("dtoverlay=vc4-kms-v3d")]
    assert len(vc4) == (1 if "vc4-kms-v3d" in stock else 0)
    assert all(line.startswith("dtoverlay=vc4-kms-v3d,cma-64") for line in vc4)


def _run_reconcile_usb_data_role(
    cfg_path: Path,
    *,
    model_text: str,
) -> str:
    model = cfg_path.parent / "model"
    udc = cfg_path.parent / "udc"
    model.write_text(model_text, encoding="utf-8")
    udc.mkdir(exist_ok=True)
    result = run_bash(
        [
            "-c",
            f"source {_RENDERERS_LIB} >/dev/null 2>&1; reconcile_usb_data_role",
        ],
        timeout=15,
        env={
            **os.environ,
            "REPO_DIR": str(REPO_ROOT),
            "JTS_BOOT_CONFIG_FILE": str(cfg_path),
            "JASPER_PI_MODEL_FILE": str(model),
            "JASPER_UDC_CLASS_DIR": str(udc),
        },
    )
    if result.returncode != 0:
        raise RuntimeError(
            "reconcile_usb_data_role failed "
            f"(rc={result.returncode}): {result.stderr}"
        )
    return result.stdout


def test_reconcile_usb_data_role_keeps_pi5_peripheral(tmp_path):
    cfg = tmp_path / "config.txt"
    cfg.write_text("# stock\ndtparam=audio=on\n", encoding="utf-8")
    _run_reconcile_usb_data_role(
        cfg,
        model_text="Raspberry Pi 5 Model B Rev 1.0",
    )
    text = cfg.read_text(encoding="utf-8")
    assert "dtoverlay=dwc2,dr_mode=peripheral" in text


def test_reconcile_usb_data_role_migrates_zero_to_output_safe_host(tmp_path):
    cfg = tmp_path / "config.txt"
    cfg.write_text(
        "dtparam=audio=on\n[all]\ndtoverlay=dwc2,dr_mode=peripheral\n",
        encoding="utf-8",
    )
    _run_reconcile_usb_data_role(
        cfg,
        model_text="Raspberry Pi Zero 2 W Rev 1.0",
    )
    text = cfg.read_text(encoding="utf-8")
    assert "dtoverlay=dwc2,dr_mode=host" in text
    assert "dtoverlay=dwc2,dr_mode=peripheral" not in text


def test_reconcile_usb_data_role_zero_i2s_keeps_peripheral(tmp_path):
    cfg = tmp_path / "config.txt"
    cfg.write_text("[all]\ndtoverlay=hifiberry-dac8x\n", encoding="utf-8")
    _run_reconcile_usb_data_role(
        cfg,
        model_text="Raspberry Pi Zero 2 W Rev 1.0",
    )
    assert "dtoverlay=dwc2,dr_mode=peripheral" in cfg.read_text(encoding="utf-8")


def test_reconcile_usb_data_role_is_idempotent(tmp_path):
    cfg = tmp_path / "config.txt"
    cfg.write_text("dtparam=audio=on\n", encoding="utf-8")
    kwargs = {"model_text": "Raspberry Pi 5 Model B Rev 1.0"}
    _run_reconcile_usb_data_role(cfg, **kwargs)
    once = cfg.read_text(encoding="utf-8")
    _run_reconcile_usb_data_role(cfg, **kwargs)
    twice = cfg.read_text(encoding="utf-8")
    assert once == twice
    assert twice.count("dtoverlay=dwc2,dr_mode=peripheral") == 1


def test_install_enables_wifi_recover_timer_with_now():
    install_sh = installer_text()
    assert "jasper-wifi-recover.service" in install_sh
    assert "jasper-wifi-recover.timer" in install_sh
    assert "jasper-wifi-scan-repair.service" in install_sh
    assert "systemctl enable --now jasper-wifi-recover.timer" in install_sh


def test_install_dry_run_exits_before_the_root_check():
    result = run_bash(
        [str(_INSTALL_SH), "--dry-run"],
        timeout=5,
    )

    assert result.returncode == 0
    assert "this script must be run as root" not in result.stderr


def test_install_dry_run_env_alias_and_plan_flag_match():
    by_flag = run_bash(
        [str(_INSTALL_SH), "--plan"],
        timeout=5,
    )
    env = os.environ.copy()
    env["JASPER_INSTALL_DRY_RUN"] = "1"
    by_env = run_bash(
        [str(_INSTALL_SH)],
        timeout=5,
        env=env,
    )

    assert by_flag.returncode == 0
    assert by_env.returncode == 0
    assert by_flag.stdout == by_env.stdout


def test_model_downloads_are_bounded_and_split_by_runtime_need():
    shell_text = "\n".join(_installer_shell_texts().values())

    assert "urllib.request.urlretrieve" not in shell_text
    assert "python\" -m jasper.cli.model_downloads" in shell_text
    assert "stage --registry openwakeword --required" in shell_text
    assert "stage --registry wake --optional" in shell_text


def test_install_help_is_clean_and_non_root():
    result = run_bash(
        [str(_INSTALL_SH), "--help"],
        timeout=5,
    )

    assert result.returncode == 0
    assert result.stdout.startswith("Usage: bash deploy/install.sh")
    assert "install.sh starting" not in result.stdout
    assert "this script must be run as root" not in result.stderr


def test_install_asound_renderer_renders_direct_outputd_dac(tmp_path: Path):
    rendered, stderr = _render_install_asound_template(
        tmp_path,
        output_dac_id="hifiberry_dac8x",
        output_dac_card="sndrpihifiberry",
    )

    assert stderr == ""
    assert "type hw" in rendered
    assert "card sndrpihifiberry" in rendered
    assert "device 0" in rendered
    assert "ctl.outputd_dac" in rendered
    assert "card sndrpihifiberry" in rendered
    _assert_no_empty_alsa_card(rendered)


def test_install_asound_renderer_unknown_output_parks_outputd_dac(tmp_path: Path):
    rendered, stderr = _render_install_asound_template(
        tmp_path,
        output_dac_id="A",
        output_dac_card="",
        output_dac_recognized="0",
    )

    assert stderr == ""
    assert "pcm.outputd_dac" in rendered
    assert "type null" in rendered
    assert "ctl.outputd_dac" not in rendered
    _assert_no_empty_alsa_card(rendered)


def test_install_asound_renderer_rejects_empty_direct_outputd_dac_card(
    tmp_path: Path,
):
    source = tmp_path / "asoundrc.jasper"
    dest = tmp_path / "asoundrc.rendered"
    source.write_text(
        "__OUTPUTD_DAC_PCM_BLOCK__\n"
        "__OUTPUTD_DAC_CTL_BLOCK__\n",
        encoding="utf-8",
    )
    script = (
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
        "OUTPUT_DAC_CARD='' && "
        "OUTPUT_DAC_ID=hifiberry_dac8x && "
        "OUTPUT_DAC_RECOGNIZED=1 && "
        f"jasper_asound_render_template {shlex.quote(str(source))} {shlex.quote(str(dest))}"
    )
    result = run_bash(
        ["-c", script],
        timeout=5,
    )

    assert result.returncode == 64
    assert "OUTPUT_DAC_CARD is required for hifiberry_dac8x" in result.stderr
    assert not dest.exists()


def _sha256_of(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_source_archive(tmp_path: Path) -> tuple[Path, str]:
    """A tar.gz shaped like a GitHub source archive: one top-level dir."""
    tree = tmp_path / "pkg-1.0"
    tree.mkdir()
    (tree / "hello.c").write_text("int main(void) { return 0; }\n")
    archive = tmp_path / "source.tar.gz"
    subprocess.run(
        ["tar", "-czf", str(archive), "-C", str(tmp_path), "pkg-1.0"],
        check=True,
        timeout=10,
    )
    return archive, _sha256_of(archive)


def _run_fetch_verified(
    url: str, sha: str, dest: Path,
) -> subprocess.CompletedProcess[str]:
    script = (
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
        f"fetch_verified_source_archive {shlex.quote(url)} "
        f"{shlex.quote(sha)} {shlex.quote(str(dest))}"
    )
    return run_bash(
        ["-c", script],
        timeout=30,
    )


def test_fetch_verified_source_archive_populates_dest(tmp_path):
    archive, sha = _make_source_archive(tmp_path)
    dest = tmp_path / "dest"

    result = _run_fetch_verified(f"file://{archive}", sha, dest)

    assert result.returncode == 0, result.stderr
    assert (dest / "hello.c").exists()


def test_fetch_verified_source_archive_preserves_dest_on_bad_hash(tmp_path):
    archive, _ = _make_source_archive(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    sentinel = dest / "previous-source.c"
    sentinel.write_text("previous good tree\n")

    result = _run_fetch_verified(f"file://{archive}", "0" * 64, dest)

    assert result.returncode != 0
    assert sentinel.exists()
    assert sentinel.read_text() == "previous good tree\n"


def test_fetch_verified_source_archive_preserves_dest_on_fetch_failure(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    sentinel = dest / "previous-source.c"
    sentinel.write_text("previous good tree\n")

    result = _run_fetch_verified(
        f"file://{tmp_path}/no-such-archive.tar.gz", "0" * 64, dest,
    )

    assert result.returncode != 0
    assert sentinel.exists()


def test_install_curl_fetches_are_bounded_and_retried():
    """A flaky Pi Wi-Fi must not hang or abort the install."""
    for path, text in _installer_shell_texts().items():
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(("curl ", "if ! curl ")) and "-o" in stripped:
                assert "--retry 3" in stripped, (path, stripped)
                assert "--retry-connrefused" in stripped, (path, stripped)
                assert "--max-time" in stripped, (path, stripped)


@pytest.mark.parametrize("exported", [True, False])
def test_install_stops_without_the_exported_requirements(tmp_path, exported):
    """There is no fallback to open version ranges."""
    (tmp_path / "deploy").mkdir()
    if exported:
        (tmp_path / "deploy/.requirements-full.txt").write_text("", encoding="utf-8")
    result = run_bash(
        [
            "-c",
            f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
            f"REPO_DIR={shlex.quote(str(tmp_path))} && "
            "require_python_requirements full",
        ],
        timeout=5,
    )
    assert (result.returncode == 0) is exported


def test_install_scripts_parse():
    for path in (_INSTALL_SH, *sorted(_INSTALL_LIB_DIR.glob("*.sh"))):
        result = run_bash(
            ["-n", str(path)],
            timeout=5,
        )
        assert result.returncode == 0, f"{path}: {result.stderr}"


# The build manifest is the verified-install marker, written as the last mutation of
# main(). See ADR-0172.

_PYTHON_RUNTIME_LIB = _INSTALL_LIB_DIR / "python-runtime.sh"


def _run_install_snippet(
    snippet: str,
    *,
    state_dir: Path | None = None,
    repo_dir: Path | None = None,
    deploy_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Source install.sh and run a snippet. Clears JASPER_DEPLOY_* that the CI runner
    may have set."""
    prelude = [
        f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null",
        "unset JASPER_DEPLOY_SHA JASPER_DEPLOY_SHA_FULL JASPER_DEPLOY_BRANCH",
    ]
    for key, val in (deploy_env or {}).items():
        prelude.append(f"export {key}={shlex.quote(val)}")
    if state_dir is not None:
        prelude.append(f"STATE_DIR={shlex.quote(str(state_dir))}")
    if repo_dir is not None:
        prelude.append(f"REPO_DIR={shlex.quote(str(repo_dir))}")
    script = " && ".join([*prelude, snippet])
    return run_bash(
        ["-c", script],
        timeout=10,
    )


def test_write_build_manifest_records_sha_and_verified_status(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    result = _run_install_snippet(
        "write_build_manifest",
        state_dir=state,
        deploy_env={
            "JASPER_DEPLOY_SHA": "abc1234",
            "JASPER_DEPLOY_SHA_FULL": "abc1234deadbeef",
            "JASPER_DEPLOY_BRANCH": "main",
        },
    )
    assert result.returncode == 0, result.stderr
    manifest = (state / "build.txt").read_text(encoding="utf-8")
    assert "JASPER_GIT_SHA=abc1234" in manifest
    assert "JASPER_GIT_SHA_FULL=abc1234deadbeef" in manifest
    assert "JASPER_GIT_BRANCH=main" in manifest
    assert "JASPER_INSTALL_AT=" in manifest
    assert "JASPER_INSTALL_STATUS=ok" in manifest


def test_a_manifest_of_an_unknown_build_does_not_name_the_previous_one(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "build.txt").write_text(
        "JASPER_GIT_SHA=cafe123\nJASPER_GIT_SHA_FULL=cafe123456789\n"
        "JASPER_GIT_BRANCH=release\nJASPER_INSTALL_AT=2026-01-01T00:00:00-00:00\n"
        "JASPER_INSTALL_STATUS=ok\n",
        encoding="utf-8",
    )
    result = _run_install_snippet(
        "write_build_manifest",
        state_dir=state,
        repo_dir=tmp_path / "not-a-git-repo",
    )
    assert result.returncode == 0, result.stderr
    manifest = (state / "build.txt").read_text(encoding="utf-8").splitlines()
    assert manifest[:3] == [
        "JASPER_GIT_SHA=unknown",
        "JASPER_GIT_SHA_FULL=unknown",
        "JASPER_GIT_BRANCH=unknown",
    ]


def test_write_build_manifest_is_atomic_tempfile_rename():
    """The direction guard would misread the half line of a torn write."""
    text = (_INSTALL_LIB_DIR / "build-manifest.sh").read_text(encoding="utf-8")
    assert "build.txt.tmp.$$" in text
    assert 'mv -f "${tmp}" "${STATE_DIR}/build.txt"' in text


@pytest.mark.parametrize(
    "seeded,preserved",
    [
        (None, False),
        ("", False),
        ("   \n", False),
        ("3f2a91c4-88de-4b0c-9a71-2d5e6f70a1b2\r\n", True),
        ("not-a-uuid\n", True),
    ],
)
def test_ensure_peer_id_publishes_a_valid_id(tmp_path, seeded, preserved):
    if not preserved and sys.platform != "linux":
        pytest.skip("peer ID generation requires the Linux kernel UUID source")
    state = tmp_path / "state"
    state.mkdir()
    peer_id = state / "peer_id"
    if seeded is not None:
        # Bytes: universal-newline translation would hide whether the CR survived.
        peer_id.write_bytes(seeded.encode())

    result = _run_install_snippet("ensure_peer_id", state_dir=state)

    assert result.returncode == 0, result.stderr
    written = peer_id.read_bytes().decode()
    assert not list(state.glob(".peer_id.*")), "tempfile left behind"
    if preserved:
        assert written == seeded
    else:
        assert re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            written.strip(),
        )
        assert stat.S_IMODE(peer_id.stat().st_mode) == 0o644


def test_resolve_build_sha_short_prefers_deploy_env(tmp_path):
    result = _run_install_snippet(
        "resolve_build_sha_short",
        state_dir=tmp_path,
        repo_dir=tmp_path,  # non-git, so only the env var can answer
        deploy_env={"JASPER_DEPLOY_SHA": "feedface"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "feedface"


def test_build_manifest_not_written_during_python_runtime_install():
    """Only main() may call it, as its final step. See ADR-0172."""
    python_runtime = _PYTHON_RUNTIME_LIB.read_text(encoding="utf-8")
    call_lines = [
        ln for ln in python_runtime.splitlines()
        if ln.strip() == "write_build_manifest"
    ]
    assert not call_lines, (
        "write_build_manifest must not be CALLED from the python-runtime "
        "install steps (it is main()'s final, verified-success step): "
        f"{call_lines}"
    )

def test_landing_page_app_css_version_uses_resolved_build_sha():
    """build.txt is written last, so the asset cache key must not come from it:
    browsers would keep the prior deploy's assets."""
    text = (_INSTALL_LIB_DIR / "web-services.sh").read_text(encoding="utf-8")
    start = text.index("install_management_static_assets() {")
    fn = text[start: text.index("\ninstall_nginx_site() {", start)]
    assert 'app_css_ver="$(resolve_build_sha_short)"' in fn
    assert "grep -E '^JASPER_GIT_SHA='" not in fn


# build-sandbox.sh: RAM-aware, cgroup-contained builds. See ADR-0163.

def _build_sandbox_props(
    tmp_path: Path,
    label: str = "demo",
    memtotal_kb: int = 1_014_768,
    extra_env: dict | None = None,
) -> str:
    """The property list for a synthetic MemTotal, so MemoryHigh is deterministic."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal:       {memtotal_kb} kB\n", encoding="utf-8")
    env = os.environ.copy()
    env["JASPER_MEMINFO_FILE"] = str(meminfo)
    if extra_env:
        env.update(extra_env)
    result = run_bash(
        ["-c",
         f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
         f"build_sandbox_props {shlex.quote(label)}"],
        timeout=5, env=env,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _run_contained_build(
    script_tail: str, extra_env: dict | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    return run_bash(
        ["-c",
         f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && {script_tail}"],
        timeout=10, env=env,
    )


@pytest.mark.parametrize(
    ("memtotal_kb", "low", "jobs", "memory_high", "tier"),
    [
        (425984, True, 1, 362086, "low"),
        (1014768, True, 2, 862552, "low"),
        (2031616, False, 4, 1726873, "constrained"),
        (None, False, 1, None, "unknown"),
    ],
)
def test_one_memtotal_decides_the_whole_build_policy(
    tmp_path, memtotal_kb, low, jobs, memory_high, tier
):
    meminfo = tmp_path / "meminfo"
    if memtotal_kb is not None:
        meminfo.write_text(f"MemTotal:       {memtotal_kb} kB\n", encoding="utf-8")

    result = _run_contained_build(
        'low_memory_host && echo "low"; echo "jobs $(build_sandbox_jobs)"; '
        "build_sandbox_props demo; rust_cargo_build_env; detect_hardware_tier",
        extra_env={
            "JASPER_MEMINFO_FILE": str(meminfo),
            "JASPER_BUILD_NPROC": "4",
        },
    )

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert ("low" in lines) is low
    assert f"jobs {jobs}" in lines
    high = [line for line in lines if line.startswith("--property=MemoryHigh=")]
    assert high == ([f"--property=MemoryHigh={memory_high}K"] if memory_high else [])
    assert [line for line in lines if line.startswith("CARGO_")] == (
        [
            "CARGO_BUILD_JOBS=1",
            "CARGO_PROFILE_RELEASE_LTO=false",
            "CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16",
            "CARGO_PROFILE_RELEASE_OPT_LEVEL=2",
        ]
        if low
        else []
    )
    assert f"tier={tier}" in lines[-1].split()


def test_build_sandbox_jobs_never_exceeds_the_cpu_count(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16264848 kB\n", encoding="utf-8")
    result = _run_contained_build(
        "build_sandbox_jobs",
        extra_env={"JASPER_MEMINFO_FILE": str(meminfo), "JASPER_BUILD_NPROC": "2"},
    )
    assert result.stdout.split() == ["2"]


def test_build_sandbox_props_is_inverse_of_audio_daemon_policy(tmp_path):
    """A build is the preferred OOM victim, yields CPU/IO and MAY swap: without swap
    a big -O3 translation unit cannot complete on a 1 GB Pi."""
    props = _build_sandbox_props(tmp_path)
    # `systemd-run --scope` rejects this exec property ("Unknown assignment"), which
    # breaks every deploy; choom sets the score instead.
    assert "OOMScoreAdjust" not in props
    assert "--property=CPUWeight=20" in props
    assert "--property=IOWeight=20" in props
    assert "--property=MemoryAccounting=yes" in props
    assert "MemorySwapMax" not in props


@pytest.mark.skipif(
    shutil.which("choom") is None,
    reason="choom (util-linux) absent on this host; verified on the Linux Pi/CI",
)
def test_build_sandbox_oom_prefix_uses_choom_kill_me_first():
    """choom sets the oom_score_adj that a `systemd-run --scope` unit cannot take."""
    r = _run_contained_build("build_sandbox_oom_prefix")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["choom", "-n", "900", "--"]


def test_build_sandbox_props_hard_caps_are_opt_in(tmp_path):
    """Off by default: a low cap kills a legitimate compile or a slow Zero 2 W build."""
    default = _build_sandbox_props(tmp_path)
    assert "MemoryMax" not in default
    assert "RuntimeMaxSec" not in default

    opted = _build_sandbox_props(tmp_path, extra_env={
        "JASPER_BUILD_SANDBOX_MEMORY_MAX": "700M",
        "JASPER_BUILD_SANDBOX_RUNTIME_MAX": "45min",
    })
    assert "--property=MemoryMax=700M" in opted
    assert "--property=RuntimeMaxSec=45min" in opted


def test_build_swap_setup_and_cleanup_use_high_priority_swap(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "calls.log"
    swap_path = tmp_path / "jasper-build.swap"
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       1014768 kB\n", encoding="utf-8")

    for name in ("mkswap", "swapon", "swapoff"):
        script = fake_bin / name
        script.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s %s\\n' {name!r} \"$*\" >> {shlex.quote(str(log))}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    fallocate = fake_bin / "fallocate"
    fallocate.write_text(
        "#!/usr/bin/env bash\n"
        "while [[ $# -gt 0 ]]; do\n"
        "  case \"$1\" in -l) shift 2 ;; *) path=\"$1\"; shift ;;\n"
        "  esac\n"
        "done\n"
        "printf x > \"$path\"\n",
        encoding="utf-8",
    )
    fallocate.chmod(0o755)

    result = _run_contained_build(
        "BUILD_SWAP_SIZE_MB=1; setup_build_swap_if_needed && "
        "[[ -f ${JASPER_BUILD_SWAP_PATH} ]] && "
        "cleanup_build_swap && "
        "[[ ! -e ${JASPER_BUILD_SWAP_PATH} ]]",
        extra_env={
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "JASPER_MEMINFO_FILE": str(meminfo),
            "JASPER_BUILD_SWAP_PATH": str(swap_path),
        },
    )

    assert result.returncode == 0, result.stderr + result.stdout
    calls = log.read_text(encoding="utf-8")
    assert f"mkswap {swap_path}" in calls
    assert f"swapon -p 200 {swap_path}" in calls
    assert f"swapoff {swap_path}" in calls


@pytest.mark.parametrize(
    ("memtotal_kb", "calls"),
    [
        (425984, ["park", "first build"]),
        (1014768, ["first build", "park"]),
        (2031616, ["first build"]),
    ],
)
def test_a_low_memory_host_parks_its_audio_once(tmp_path, memtotal_kb, calls):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal:       {memtotal_kb} kB\n", encoding="utf-8")

    result = _run_contained_build(
        "_build_sandbox_log() { :; }; systemctl() { return 3; }; "
        "park_audio_clients_for_core_graph_restart() { echo park; }; "
        "park_smallest_host_units; echo 'first build'; "
        "park_units_before_build; park_units_before_build",
        extra_env={"JASPER_MEMINFO_FILE": str(meminfo)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == calls


@pytest.mark.parametrize(
    ("source", "artifact", "step"),
    [
        (
            "rust/src",
            "cache/target/release/jasper-fanin",
            "build_install_rust_daemon jasper-fanin $ROOT/cache",
        ),
        (
            "c/jts-ring-ioplug/src",
            "cache/libasound_module_pcm_jts_ring.so",
            "build_install_jts_ring_ioplug $ROOT/cache",
        ),
    ],
)
def test_only_an_unchanged_source_and_artifact_skip_the_build_and_the_park(
    tmp_path, source, artifact, step
):
    """`replaced`: another installer built into the same path without a stamp."""
    inputs = tmp_path / "repo" / source
    inputs.parent.mkdir(parents=True)
    inputs.write_text("one\n", encoding="utf-8")
    script = f"""
ROOT={shlex.quote(str(tmp_path))}; REPO_DIR=$ROOT/repo
JTS_RING_IOPLUG_PROVENANCE=$ROOT/record; JTS_RING_ALSA_PLUGIN_DIR=$ROOT; FANIN_BIN=$ROOT/bin/fanin
artifact=$ROOT/{artifact}
chown() {{ :; }}; install_file_atomic() {{ :; }}; record_ring_ioplug_provenance() {{ :; }}
park_units_before_build() {{ echo "event park"; }}
run_contained_build() {{
    echo "event build"; mkdir -p "${{artifact%/*}}"; : >"$artifact"; chmod 0755 "$artifact"
}}
for pass in first unchanged changed replaced; do
    [[ $pass != changed ]] || echo two >"$REPO_DIR/{source}"
    [[ $pass != replaced ]] || echo other >"$artifact"
    echo "event $pass"; {step}
done
"""

    result = _run_contained_build(script)

    assert result.returncode == 0, result.stderr
    events = [
        line.split()[1]
        for line in result.stdout.splitlines()
        if line.startswith("event ")
    ]
    did = ["park", "build"]
    assert events == ["first", *did, "unchanged", "changed", *did, "replaced", *did]


@pytest.mark.skipif(shutil.which("rsync") is None, reason="requires rsync")
def test_pip_runs_only_for_a_new_input_or_a_damaged_venv(tmp_path):
    """`reverted`: a failed run changed the venv, so the stamp of the old lock is
    not true any more. A run with no stamp makes pip again and installs each package
    again: after a power cut, pip takes empty files for installed."""
    (tmp_path / "repo/jasper").mkdir(parents=True)
    (tmp_path / "repo/deploy").mkdir()
    # An install that stopped while it made the venv.
    (tmp_path / "opt/.venv/bin").mkdir(parents=True)
    fake_pip = tmp_path / "pip"
    fake_pip.write_text(
        """#!/usr/bin/env bash
site="$ROOT/opt/.venv/lib/python3.13/site-packages"
case "$*" in
    --version) exit ;;
    *--force-reinstall*" -r "*) echo "event locked_again"; mkdir -p "$site/dep-1.dist-info" ;;
    *" -r "*) echo "event locked"; mkdir -p "$site/dep-1.dist-info" ;;
    *" -e "*) echo "event editable"; [[ ! -e "$ROOT/fail" ]] || exit 1
              touch "$ROOT/opt/.venv/bin/jasper-voice" ;;
esac
""",
        encoding="utf-8",
    )
    fake_pip.chmod(0o755)
    script = f"""
export ROOT={shlex.quote(str(tmp_path))}; REPO_DIR=$ROOT/repo; INSTALL_DIR=$ROOT/opt; ENV_DIR=$ROOT/etc
venv=$INSTALL_DIR/.venv; lock=$REPO_DIR/deploy/.requirements-streambox.txt
echo one >"$lock"; echo one >"$REPO_DIR/pyproject.toml"
for step in ensure_state_dir ensure_secrets_dir ensure_intsecrets_dir _seed_streambox_env; do
    eval "$step() {{ :; }}"
done
install() {{ mkdir -p "${{@: -1}}"; }}
python3() {{
    [[ "$2" == venv ]] || return 0
    echo "event venv"; cp "$ROOT/pip" "$3/bin/pip"; touch "$3/pyvenv.cfg"
}}
park_units_before_build() {{ echo "event park"; }}
JASPER_RETIRED_PYTHON_PACKAGES=(old "old-*.dist-info")
mkdir -p "$venv"/lib/python3.13/site-packages/{{old,old-1.dist-info}}
for pass in first unchanged source lock pyproject tools wakeword package script failed reverted; do
    echo "event $pass"
    case $pass in
        source) echo new >"$REPO_DIR/jasper/new.py" ;;
        lock) echo two >"$lock" ;;
        pyproject) echo two >"$REPO_DIR/pyproject.toml" ;;
        tools) PYTHON_BUILD_TOOLS=(pip==0) ;;
        wakeword) OPENWAKEWORD_REQUIREMENT=openwakeword==0 ;;
        package) rm -r "$venv"/lib/python3.13/site-packages/dep-1.dist-info ;;
        script) rm "$venv/bin/jasper-voice" ;;
        failed) echo three >"$lock"; touch "$ROOT/fail" ;;
        reverted) echo two >"$lock"; rm "$ROOT/fail" ;;
    esac
    ( set -e; install_jasper streambox ); rc=$?; (( rc == 0 )) || echo "event rc=$rc"
done
ls "$venv/lib/python3.13/site-packages" | sed 's/^/event /'
"""

    result = _run_contained_build(f"{{ set +e; {script} }}")

    assert result.returncode == 0, result.stderr
    events = [
        line.split()[1]
        for line in result.stdout.splitlines()
        if line.startswith("event ")
    ]
    ran = ["park", "locked", "editable"]
    assert events == [
        "first", "park", "venv", "locked_again", "editable",
        "unchanged",
        "source",
        "lock", *ran,
        "pyproject", *ran,
        "tools", *ran,
        "wakeword", *ran,
        "package", *ran,
        "script", *ran,
        "failed", *ran, "rc=1",
        "reverted", "park", "venv", "locked_again", "editable",
        "dep-1.dist-info",
    ]


def test_a_failed_rust_build_installs_and_stamps_nothing(tmp_path):
    """A stamp on the old binary would make every later deploy skip the build."""
    (tmp_path / "repo/rust").mkdir(parents=True)
    release = tmp_path / "cache/target/release"
    release.mkdir(parents=True)
    old = release / "jasper-fanin"
    old.write_text("#!/bin/sh\n", encoding="utf-8")
    old.chmod(0o755)
    script = f"""
ROOT={shlex.quote(str(tmp_path))}; REPO_DIR=$ROOT/repo; FANIN_BIN=$ROOT/bin/fanin
chown() {{ :; }}; park_units_before_build() {{ :; }}; stage_rust_crate() {{ :; }}
rust_build_cache_reset_if_stale_format() {{ :; }}
install_file_atomic() {{ echo "event installed"; }}
run_contained_build() {{ return 101; }}
rc=0; build_install_rust_daemon jasper-fanin "$ROOT/cache" || rc=$?
echo "event rc=$rc"
"""

    result = _run_contained_build(script)

    assert result.returncode == 0, result.stderr
    events = [x for x in result.stdout.splitlines() if x.startswith("event ")]
    assert events == ["event rc=1"]
    assert [p.name for p in release.iterdir()] == ["jasper-fanin"]


def _run_install_renderers(tmp_path, passes: str) -> subprocess.CompletedProcess[str]:
    rooted = tmp_path / "renderers.sh"
    rooted.write_text(
        re.sub(
            "/(etc|usr)/",
            lambda m: f"{tmp_path}{m.group(0)}",
            _RENDERERS_LIB.read_text(encoding="utf-8"),
        ),
        encoding="utf-8",
    )
    script = f"""
source {shlex.quote(str(rooted))}
ROOT={shlex.quote(str(tmp_path))}
for tool in seed_speaker_name_env install bash autoreconf systemctl apt-get getent; do
    eval "$tool() {{ :; }}"
done
binary() {{
    mkdir -p "$ROOT${{1%/*}}"
    printf '#!/bin/sh\\n[ "$1" != %s ] || echo "%s"\\n' "$2" "$3" >"$ROOT$1"
    chmod 0755 "$ROOT$1"
}}
curl() {{ echo "event fetch librespot"; }}
sha256sum() {{ if [[ "$*" == "-c -" ]]; then cat >/dev/null; else command sha256sum; fi; }}
apt() {{ binary /usr/bin/librespot --version "librespot $LIBRESPOT_VERSION"; }}
fetch_verified_source_archive() {{
    echo "event fetch ${{3##*/}}"
    mkdir -p "$3"; printf '#!/bin/sh\\n' >"$3/configure"; chmod 0755 "$3/configure"
}}
park_units_before_build() {{ echo "event park"; }}
run_contained_build() {{ echo "event build $1"; }}
make() {{
    case "$2" in
        */nqptp) binary /usr/local/bin/nqptp -V "Version: $NQPTP_VERSION" ;;
        *) binary /usr/local/bin/shairport-sync -V "$SHAIRPORT_SYNC_VERSION-AirPlay2-smi10" ;;
    esac
}}
{passes}
"""
    return _run_contained_build(script)


def test_a_renderer_is_fetched_or_built_only_for_a_new_pin_and_parks_first(tmp_path):
    result = _run_install_renderers(tmp_path, """
for pass in first current unstamped repinned; do
    echo "event $pass"
    [[ $pass != unstamped ]] || rm "$ROOT"/usr/bin/*.jts-key "$ROOT"/usr/local/bin/*.jts-key
    [[ $pass != repinned ]] || { RASPOTIFY_SHA256=new; NQPTP_SHA256=new; SHAIRPORT_SYNC_SHA256=new; }
    install_renderers
done
""")

    assert result.returncode == 0, result.stderr
    pinned = [
        "fetch librespot", "fetch nqptp", "park", "build nqptp",
        "fetch shairport-sync", "park", "build shairport-sync",
    ]
    assert [
        line.removeprefix("event ")
        for line in result.stdout.splitlines()
        if line.startswith("event ")
    ] == [
        "first", *pinned, "current", "unstamped", "repinned", *pinned,
    ]


def test_a_shairport_that_make_install_did_not_place_stops_the_install(tmp_path):
    """`make install` may fail at its unit-file step, but not before the binary."""
    result = _run_install_renderers(tmp_path, """
eval "$(declare -f make | sed '1s/make/real_make/')"
make() { [[ "$2" != */shairport-sync ]] || return 1; real_make "$@"; }
_record_parked_unit() { echo "event recorded $1"; }
binary /usr/local/bin/shairport-sync -V 4.3.7-AirPlay2
set -e
install_renderers
""")

    assert result.returncode != 0
    assert "event recorded shairport-sync.service" in result.stdout.splitlines()
    assert not (tmp_path / "usr/local/bin/shairport-sync.jts-key").exists()


def _systemd_run_stub(tmp_path: Path, rc: int) -> tuple[dict[str, str], Path]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    argv_log = tmp_path / "systemd-run.argv"
    stub = fake_bin / "systemd-run"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" > {shlex.quote(str(argv_log))}\n'
        f"exit {rc}\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return {"PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}, argv_log


def test_run_doctor_summary_bounds_the_core_doctor_and_returns_its_code(tmp_path):
    env, argv_log = _systemd_run_stub(tmp_path, 3)

    r = _run_contained_build("run_doctor_summary", extra_env=env)

    assert r.returncode == 3, r.stderr + r.stdout
    argv = argv_log.read_text(encoding="utf-8").split()
    assert "/opt/jasper/.venv/bin/jasper-doctor" in argv
    assert "--core" in argv
    assert "MemoryMax=96M" in argv
    assert "RuntimeMaxSec=60" in argv  # not TimeoutStartSec: See ADR-0242.


def test_build_sandbox_active_false_when_disabled():
    r = _run_contained_build(
        "_build_sandbox_active && echo active || echo inactive",
        extra_env={"JASPER_BUILD_SANDBOX": "0"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().endswith("inactive")


def test_build_sandbox_disabled_runs_command_directly():
    r = _run_contained_build(
        "run_contained_build demo -- bash -c 'echo ran $((1+1))'",
        extra_env={"JASPER_BUILD_SANDBOX": "0"})
    assert r.returncode == 0, r.stderr
    assert "ran 2" in r.stdout


def test_build_sandbox_propagates_failure_without_double_run():
    """A second, uncontained run would mask the failure."""
    r = _run_contained_build(
        "run_contained_build demo -- bash -c 'echo once; exit 3'",
        extra_env={"JASPER_BUILD_SANDBOX": "0"})
    assert r.returncode == 3
    assert r.stdout.count("once") == 1


def test_run_contained_build_invokes_systemd_run_scope_with_policy(tmp_path):
    """A --scope unit rejects OOMScoreAdjust, and a build must have no swap cap."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "systemd-run"
    stub.write_text(
        '#!/usr/bin/env bash\nfor a in "$@"; do printf "ARG=%s\\n" "$a"; done\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       1014768 kB\n", encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["JASPER_BUILD_SANDBOX"] = "1"  # the stub satisfies command -v
    env["JASPER_MEMINFO_FILE"] = str(meminfo)
    result = run_bash(
        ["-c",
         f"source {shlex.quote(str(_INSTALL_SH))} >/dev/null && "
         "run_contained_build demo -- echo HELLO WORLD"],
        timeout=10, env=env,
    )
    assert result.returncode == 0, result.stderr
    args = [ln[len("ARG="):] for ln in result.stdout.splitlines()
            if ln.startswith("ARG=")]
    assert "--scope" in args
    assert not any("OOMScoreAdjust" in a for a in args)
    assert "--property=MemoryAccounting=yes" in args
    assert not any("MemorySwapMax" in a for a in args)
    assert "--" in args
    assert args[-3:] == ["echo", "HELLO", "WORLD"]


# Low-memory build park / unpark (#2178). The assertions read the final unit states of a
# fake `systemctl`: a text check cannot tell a full restore from a half restore.

# Models only the verbs that the park path uses. Flags are ignored except `--now`. Exit
# codes follow systemd: `is-active` exits 3 when inactive, `is-enabled` is non-zero for
# a disabled unit but still prints the state (default `enabled`).
_FAKE_SYSTEMCTL = """#!/usr/bin/env bash
state="${JTS_FAKE_SYSTEMCTL_STATE}"
printf '%s\\n' "$*" >>"${state}/calls"

verb=""
units=""
for arg in "$@"; do
    case "${arg}" in
        -*) continue ;;
    esac
    if [[ -z "${verb}" ]]; then
        verb="${arg}"
    else
        units="${units} ${arg}"
    fi
done

case "${verb}" in
    is-active)
        for unit in ${units}; do
            [[ -e "${state}/active/${unit}" ]] || exit 3
        done
        exit 0
        ;;
    is-enabled)
        rc=0
        for unit in ${units}; do
            if [[ -e "${state}/enabled/${unit}" ]]; then
                value="$(cat "${state}/enabled/${unit}")"
                echo "${value}"
                # Real systemd exits non-zero for disabled/masked while still
                # printing the state, so the caller must read stdout, not $?.
                # static/indirect/generated exit 0.
                case "${value}" in
                    disabled|masked|masked-runtime) rc=1 ;;
                esac
            else
                echo enabled
            fi
        done
        exit "${rc}"
        ;;
    start|restart|try-restart)
        for unit in ${units}; do
            if grep -qxF "${unit}" "${state}/failstart" 2>/dev/null; then
                echo "Job for ${unit} failed." >&2
                exit 1
            fi
            # Real systemd refuses outright to start a masked unit, so a
            # caller that decides to try one must see the failure. `masked*`
            # covers `masked-runtime`, systemd's /run-scoped mask.
            if [[ "$(cat "${state}/enabled/${unit}" 2>/dev/null)" == masked* ]]; then
                echo "Failed to start ${unit}: Unit ${unit} is masked." >&2
                exit 1
            fi
            : >"${state}/active/${unit}"
        done
        exit 0
        ;;
    stop)
        for unit in ${units}; do
            rm -f "${state}/active/${unit}"
        done
        exit 0
        ;;
    disable|mask)
        for unit in ${units}; do
            case "${verb}" in
                disable) echo disabled >"${state}/enabled/${unit}" ;;
                mask)
                    # `mask --runtime` masks into /run rather than /etc, and
                    # systemd reports that unit as `masked-runtime`.
                    case " $* " in
                        *" --runtime "*)
                            echo masked-runtime >"${state}/enabled/${unit}" ;;
                        *) echo masked >"${state}/enabled/${unit}" ;;
                    esac
                    ;;
            esac
            case " $* " in
                *" --now "*) rm -f "${state}/active/${unit}" ;;
            esac
        done
        exit 0
        ;;
esac
exit 0
"""

# Forces the low-memory park on: `low_memory_host` depends on the host's MemTotal.
# `mark_trap` marks the start of the EXIT trap's calls.
_PARK_DRIVER = """set -euo pipefail
# systemd-units.sh interpolates SYSTEMD_DIR into a top-level array literal, so
# it must be set before the source (install.sh sets it at its own top).
SYSTEMD_DIR="/etc/systemd/system"
# install.sh also sets STATE_DIR; park_streambox_brain_units removes a marker
# under it, so point it at the sandbox rather than the host's /var/lib/jasper.
STATE_DIR="${JTS_FAKE_SYSTEMCTL_STATE}"
source "${REPO_DIR}/deploy/lib/install/build-sandbox.sh"
source "${REPO_DIR}/deploy/lib/install/systemd-units.sh"
FANIN_COUPLING_ENTRY_LOCK="${JTS_FAKE_SYSTEMCTL_STATE}/coupling.lock"
FANIN_COUPLING_FENCE_DROPIN="${JTS_FAKE_SYSTEMCTL_STATE}/run/coupling-fence.conf"
low_memory_host() { return 0; }
mark_trap() { printf 'SENTINEL\\n' >>"${JTS_FAKE_SYSTEMCTL_STATE}/calls"; }
trap install_exit_cleanup EXIT
park_units_before_build
eval "${JTS_SCENARIO}"
"""


class _ParkRun:
    def __init__(self, returncode: int, stdout: str, stderr: str,
                 calls: list[str], active: set[str], syslog: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls = calls
        self.active = active
        self.syslog = syslog

    def trap_calls(self) -> list[str]:
        assert "SENTINEL" in self.calls, "scenario did not call mark_trap"
        return self.calls[self.calls.index("SENTINEL") + 1:]

    def started_by_trap(self) -> list[str]:
        return [
            call.split()[-1]
            for call in self.trap_calls()
            if call.startswith("start ")
        ]


def _run_park_cycle(
    tmp_path: Path,
    *,
    active: list[str],
    scenario: str,
    enablement: dict[str, str] | None = None,
    failstart: list[str] | None = None,
) -> _ParkRun:
    state = tmp_path / "state"
    (state / "active").mkdir(parents=True)
    (state / "enabled").mkdir(parents=True)
    (state / "calls").write_text("", encoding="utf-8")
    for unit in active:
        (state / "active" / unit).write_text("", encoding="utf-8")
    for unit, value in (enablement or {}).items():
        (state / "enabled" / unit).write_text(f"{value}\n", encoding="utf-8")
    if failstart:
        (state / "failstart").write_text(
            "\n".join(failstart) + "\n", encoding="utf-8"
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "systemctl"
    fake.write_text(_FAKE_SYSTEMCTL, encoding="utf-8")
    fake.chmod(0o755)
    # `_build_sandbox_log` mirrors every event to syslog through `logger`.
    syslog = state / "syslog"
    logger = bin_dir / "logger"
    logger.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"{syslog}"\nexit 0\n',
        encoding="utf-8",
    )
    logger.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "REPO_DIR": str(REPO_ROOT),
            "JTS_FAKE_SYSTEMCTL_STATE": str(state),
            "JTS_SCENARIO": scenario,
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
        }
    )
    result = run_bash(
        ["-c", _PARK_DRIVER],
        env=env,
        timeout=60,
    )
    calls = [
        line for line in
        (state / "calls").read_text(encoding="utf-8").splitlines() if line
    ]
    # Harness self-check: a driver that dies while sourcing parks nothing, so every unit
    # is still active and the tests pass for the wrong reason.
    assert "unbound variable" not in result.stderr, result.stderr
    assert any(call.startswith("stop ") for call in calls), (
        f"driver never reached the park; stderr={result.stderr!r}"
    )
    return _ParkRun(
        result.returncode,
        result.stdout,
        result.stderr,
        calls,
        {p.name for p in (state / "active").iterdir()},
        syslog.read_text(encoding="utf-8") if syslog.exists() else "",
    )


def test_aborted_install_restores_units_from_both_park_phases(tmp_path):
    """`park_units_before_build` stops units in two phases. To restore only the
    second is worse than nothing: /system/ answers 200 while the speaker has no
    output owner and no renderers (#2178)."""
    phase_one = [
        "shairport-sync.service",
        "nqptp.service",
        "librespot.service",
        "bluealsa-aplay.service",
        "jasper-outputd.service",
        "jasper-mux.service",
        "jasper-voice.service",
    ]
    phase_two = [
        "jasper-fanin.service",
        "jasper-camilla.service",
        "jasper-control.service",
        "jasper-web.service",
    ]
    run = _run_park_cycle(
        tmp_path,
        active=phase_one + phase_two,
        scenario="mark_trap; exit 1",
    )

    assert run.returncode == 1, run.stderr
    still_dead = sorted(set(phase_one + phase_two) - run.active)
    assert not still_dead, (
        f"aborted install left these units stopped: {still_dead}"
    )


def test_park_stops_fanin_before_outputd(tmp_path):
    """With outputd gone, fanin's mixer loop loses its pacer and its RT thread trips
    RLIMIT_RTTIME (SIGKILL) within ~1 s."""
    run = _run_park_cycle(
        tmp_path,
        active=["jasper-fanin.service", "jasper-outputd.service"],
        scenario="mark_trap; exit 1",
    )

    stops = [call.split()[-1] for call in run.calls if call.startswith("stop ")]
    assert stops.index("jasper-fanin.service") < stops.index(
        "jasper-outputd.service"
    ), f"jasper-fanin must be stopped before jasper-outputd; got {stops}"


def test_aborted_install_restores_the_graph_before_its_renderers(tmp_path):
    """The restore order follows the units' own After= chain."""
    run = _run_park_cycle(
        tmp_path,
        active=[
            "shairport-sync.service",
            "librespot.service",
            "jasper-mux.service",
            "jasper-outputd.service",
            "jasper-fanin.service",
            "jasper-camilla.service",
            "jasper-control.service",
        ],
        scenario="mark_trap; exit 1",
    )

    started = run.started_by_trap()
    for earlier, later in (
        ("jasper-outputd.service", "jasper-mux.service"),
        ("jasper-fanin.service", "jasper-mux.service"),
        ("jasper-camilla.service", "jasper-mux.service"),
        ("jasper-mux.service", "shairport-sync.service"),
        ("jasper-mux.service", "librespot.service"),
        ("jasper-mux.service", "jasper-control.service"),
    ):
        assert started.index(earlier) < started.index(later), (
            f"{earlier} must be restored before {later}; got {started}"
        )


def test_unpark_does_not_start_units_that_were_already_stopped(tmp_path):
    """An aborted install must not turn a source back on that the household turned off."""
    run = _run_park_cycle(
        tmp_path,
        active=["shairport-sync.service", "jasper-control.service"],
        scenario="mark_trap; exit 1",
    )

    assert "librespot.service" not in run.started_by_trap()
    assert "librespot.service" not in run.active
    assert "shairport-sync.service" in run.active


def test_unpark_leaves_units_the_install_deliberately_disabled_alone(tmp_path):
    """On a full to streambox conversion, `park_streambox_brain_units` disables these
    after the snapshot. The trap also runs on the success path."""
    brain = [
        "jasper-aec-init.service",
        "jasper-aec-reconcile.service",
    ]
    run = _run_park_cycle(
        tmp_path,
        active=brain + ["jasper-control.service", "shairport-sync.service"],
        scenario="park_streambox_brain_units; mark_trap; exit 1",
    )

    started = run.started_by_trap()
    for unit in brain:
        assert unit not in started, f"{unit} was deliberately disabled"
        assert unit not in run.active
    assert "jasper-control.service" in run.active
    assert "shairport-sync.service" in run.active


@pytest.mark.parametrize(
    ("verb", "state"),
    [
        ("disable", "disabled"),
        ("mask", "masked"),
        ("mask --runtime", "masked-runtime"),
    ],
)
def test_unpark_skips_a_unit_this_install_turned_off(tmp_path, verb, state):
    """Every deliberate-off transition skips; `static` is not one of them.

    `static` is what a socket-activated unit with no [Install] section reports, such as
    every wizard `.service`. `masked-runtime` is systemd's /run-scoped mask; no in-repo
    path makes it. The state changes after the park snapshot: that is what tells "turned
    off by this install" from "was already off".
    """
    run = _run_park_cycle(
        tmp_path,
        active=[
            "librespot.service",
            "jasper-web.service",
            "jasper-control.service",
        ],
        enablement={"jasper-web.service": "static"},
        scenario=f"systemctl {verb} librespot.service; mark_trap; exit 1",
    )

    started = run.started_by_trap()
    assert "librespot.service" not in started
    assert "librespot.service" not in run.active
    assert f"state={state}" in run.syslog, run.syslog
    assert "jasper-web.service" in run.active
    assert "jasper-control.service" in run.active


def test_unpark_restores_a_running_unit_that_was_always_disabled(tmp_path):
    """`disabled` is not intent; a CHANGE of enablement during the install is.

    `jasper-snapclient` and `-snapserver` ship disabled and jasper-grouping-reconcile
    starts them. That oneshot has no timer, so a bonded speaker would stay silent until
    a reboot.
    """
    snapcast = ["jasper-snapclient.service", "jasper-snapserver.service"]
    run = _run_park_cycle(
        tmp_path,
        active=snapcast + ["jasper-outputd.service", "jasper-control.service"],
        enablement=dict.fromkeys(snapcast, "disabled"),
        scenario="mark_trap; exit 1",
    )

    started = run.started_by_trap()
    for unit in snapcast:
        assert unit in started, f"{unit} was parked while running and dropped"
        assert unit in run.active
    assert "left off on purpose" not in run.syslog, run.syslog
    assert "jasper-outputd.service" in run.active
    assert "jasper-control.service" in run.active


@pytest.mark.parametrize(
    ("mask_state", "remask"),
    [
        ("masked", "systemctl mask jasper-voice.service"),
        ("masked-runtime", "systemctl mask --runtime jasper-voice.service"),
    ],
)
def test_unpark_reports_a_masked_unit_it_cannot_put_back(
    tmp_path, mask_state, remask
):
    """A running but masked unit is stopped by the park, and systemd then refuses to
    start it.

    The enablement did not change, so this is a failed restore, not `left off on
    purpose`. The hint must unmask first, then mask again in the same scope: a
    `masked-runtime` unit re-masked without `--runtime` would get a permanent /etc mask.
    """
    run = _run_park_cycle(
        tmp_path,
        active=["jasper-voice.service", "jasper-control.service"],
        enablement={"jasper-voice.service": mask_state},
        scenario="mark_trap; exit 1",
    )

    assert "jasper-voice.service" not in run.active
    assert "left off on purpose" not in run.syslog, run.syslog
    assert (
        "event=build_sandbox.unpark_failed "
        "unit=jasper-voice.service recover=systemctl unmask "
        "jasper-voice.service && systemctl start jasper-voice.service "
        f"&& {remask}" in run.syslog
    ), run.syslog
    assert "could not restart jasper-voice.service" in run.stderr
    assert (
        "recover with: sudo systemctl unmask jasper-voice.service "
        "&& sudo systemctl start jasper-voice.service "
        f"&& sudo {remask}" in run.stderr
    ), run.stderr
    assert "jasper-control.service" in run.active


def test_unpark_is_a_no_op_when_the_install_already_restarted_everything(
    tmp_path,
):
    """The trap is recovery, not a second restart pass."""
    units = [
        "shairport-sync.service",
        "jasper-outputd.service",
        "jasper-fanin.service",
        "jasper-control.service",
    ]
    restart = "; ".join(f"systemctl start {unit}" for unit in units)
    run = _run_park_cycle(
        tmp_path,
        active=units,
        scenario=f"{restart}; mark_trap; exit 0",
    )

    assert run.returncode == 0, run.stderr
    assert run.started_by_trap() == []
    assert run.active == set(units)


def test_unpark_logs_a_stable_event_token_when_a_unit_will_not_restart(
    tmp_path,
):
    run = _run_park_cycle(
        tmp_path,
        active=["shairport-sync.service", "jasper-control.service"],
        scenario="mark_trap; exit 1",
        failstart=["shairport-sync.service"],
    )

    assert "shairport-sync.service" not in run.active
    assert "could not restart shairport-sync.service" in run.stderr
    assert (
        "event=build_sandbox.unpark_failed "
        "unit=shairport-sync.service recover=systemctl start "
        "shairport-sync.service" in run.syslog
    ), run.syslog
    # Not masked, so the hint must stay the plain start.
    assert "unmask" not in run.stderr, run.stderr
    assert "unmask" not in run.syslog, run.syslog
    assert "event=build_sandbox.unpark " in run.syslog
    assert "restored=1 failed=1" in run.syslog, run.syslog
    assert "jasper-control.service" in run.active


def test_unpark_summary_records_the_zero_restored_case(tmp_path):
    units = ["shairport-sync.service", "jasper-control.service"]
    restart = "; ".join(f"systemctl start {unit}" for unit in units)
    run = _run_park_cycle(
        tmp_path, active=units, scenario=f"{restart}; mark_trap; exit 0"
    )
    assert "event=build_sandbox.unpark " in run.syslog
    assert "restored=0 failed=0" in run.syslog, run.syslog


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("exit 0", 0),
        ("exit 1", 1),
        ("exit 7", 7),
        ("false", 1),  # set -e abort
        ("(exit 42)", 42),
    ],
)
def test_install_exit_cleanup_preserves_the_installers_exit_status(
    tmp_path, scenario, expected
):
    """scripts/deploy-to-pi.sh gates the whole deploy on this status."""
    run = _run_park_cycle(
        tmp_path,
        active=["shairport-sync.service", "jasper-control.service"],
        scenario=scenario,
    )
    assert run.returncode == expected, run.stderr
    assert "shairport-sync.service" in run.active


def test_exit_trap_still_unparks_when_swap_cleanup_fails(tmp_path):
    """Under `set -e` an unguarded failing command aborts the trap, so the unpark
    never runs. `cleanup_build_swap || true` is that guard: `swapoff` can fail."""
    units = [
        "shairport-sync.service",
        "jasper-outputd.service",
        "jasper-control.service",
    ]
    run = _run_park_cycle(
        tmp_path,
        active=units,
        scenario="cleanup_build_swap() { return 1; }; mark_trap; exit 5",
    )

    assert run.returncode == 5, run.stderr
    for unit in units:
        assert unit in run.active, (
            f"{unit} was left dead: a failing cleanup step aborted the trap "
            f"before the unpark could run. stderr={run.stderr!r}"
        )


def test_exit_trap_finishes_the_unpark_when_its_own_logging_fails(tmp_path):
    """`_call_if_defined` runs the unpark under `|| true`, which suspends `set -e` for the
    whole restore loop. Without it the first failing `_build_sandbox_log` strands every
    unit after it.

    As shipped the log function cannot fail, so this stub is the only way to reach that
    path.
    """
    # Restore order: the parked entries of JASPER_UNIT_UNPARK_FIRST, then the rest in
    # park order. The SECOND one fails, so four units are behind the abort point.
    units = [
        "jasper-outputd.service",
        "jasper-fanin.service",
        "jasper-camilla.service",
        "jasper-mux.service",
        "jasper-control.service",
        "shairport-sync.service",
    ]
    run = _run_park_cycle(
        tmp_path,
        active=units,
        failstart=["jasper-fanin.service"],
        scenario=(
            "_build_sandbox_log() { "
            'echo "  build-sandbox: $2"; '
            'logger -t jasper-install -- "event=build_sandbox.$1 $2"; '
            "return 1; }; "
            "mark_trap; exit 5"
        ),
    )

    # Proof that the log stub ran from inside the loop.
    assert (
        "event=build_sandbox.unpark_failed "
        "unit=jasper-fanin.service" in run.syslog
    ), run.syslog
    for unit in units:
        if unit == "jasper-fanin.service":
            continue
        assert unit in run.active, (
            f"{unit} was left dead: a failing log inside the unpark aborted "
            f"the restore loop before reaching it. stderr={run.stderr!r}"
        )
    # The summary is the last statement of the unpark: the loop ran to the end.
    assert "restored=5 failed=1" in run.syslog, run.syslog
    # An abort after the log line would lose this recovery command.
    assert "could not restart jasper-fanin.service" in run.stderr, run.stderr
    assert run.returncode == 5, run.stderr


def test_retire_leftovers_removes_only_listed_paths_and_is_idempotent(tmp_path):
    retired = tmp_path / "retired.json"
    retired.write_text("obsolete")
    current = tmp_path / "current.json"
    current.write_text("current")
    paths = [retired, tmp_path / "absent.json"]
    outputd_env = tmp_path / "outputd.env"
    outputd_env.write_text(
        "JASPER_OUTPUTD_SINK=single_alsa\n"
        "JASPER_OUTPUTD_CONTENT_BRIDGE=shm_ring\n"
        "JASPER_OUTPUTD_CONTENT_FORMAT=S32_LE\n"
        "JASPER_OUTPUTD_DAC_PCM=outputd_dac\n"
        "JASPER_OUTPUTD_DAC_FORMAT=S24_LE\n"
        "JASPER_OUTPUTD_ACTIVE_LANE=1\n"
        "JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=1\n"
        "JASPER_OUTPUTD_SHM_RING_PATH=/dev/shm/jts-ring/active-content.ring\n"
    )
    result = run_bash(
        [
            "-euc",
            f"source {shlex.quote(str(_INSTALL_LIB_DIR.parent / 'jasper-env-file.sh'))}\n"
            f"source {shlex.quote(str(_INSTALL_LIB_DIR / 'retirements.sh'))}\n"
            "systemctl() { :; }\n"
            f"JASPER_OUTPUTD_ENV_FILE={shlex.quote(str(outputd_env))}\n"
            f"JASPER_RETIRED_FILES=({' '.join(shlex.quote(str(p)) for p in paths)})\n"
            "retire_leftovers\nretire_leftovers\n",
        ],
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert not any(p.exists() for p in paths)
    assert current.read_text() == "current"
    assert outputd_env.read_text() == "JASPER_OUTPUTD_DAC_FORMAT=S24_LE\nJASPER_OUTPUTD_ACTIVE_LANE=1\n"


def test_every_retired_unit_file_has_its_unit_stopped_first():
    result = run_bash(
        [
            "-euc",
            f"source {shlex.quote(str(_INSTALL_LIB_DIR / 'retirements.sh'))}\n"
            'printf "%s\\n" "${JASPER_RETIRED_FILES[@]}"\n'
            'printf -- "--\\n"\n'
            'printf "%s\\n" "${JASPER_RETIRED_UNITS[@]}"\n',
        ],
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    files, units = result.stdout.split("--\n")
    unit_files = {
        Path(row).name
        for row in files.splitlines()
        if row.startswith("/etc/systemd/system/")
        and row.endswith((".service", ".path", ".timer", ".socket"))
    }
    assert unit_files
    assert unit_files == set(units.splitlines())
