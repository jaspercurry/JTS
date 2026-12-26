# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from jasper.platform import park_record
from tests.reconcile_fixtures import fake_systemctl, systemctl_log
from tests.systemd_unit_helpers import values_for

REPO = Path(__file__).resolve().parents[1]
FAILURE_RECONCILE = REPO / "deploy" / "bin" / "jasper-outputd-failure-reconcile"
UNPARK = REPO / "deploy" / "bin" / "jasper-unpark"
HARDWARE_RECONCILE = REPO / "deploy" / "bin" / "jasper-audio-hardware-reconcile"
RECOVER = REPO / "deploy" / "bin" / "jasper-recover"
INSTALL_UNITS = REPO / "deploy" / "lib" / "install" / "systemd-units.sh"


def _write_executable(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run(script: Path, park: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script), *args],
        env={**os.environ, "JASPER_OUTPUTD_RECONCILE_PARK_STATE": str(park), **env},
        text=True, capture_output=True, check=False,
    )


def test_output_hardware_hotplug_requests_reconcile_without_blocking(
    tmp_path: Path,
) -> None:
    log = tmp_path / "systemctl.log"
    fake_systemctl = _write_executable(
        tmp_path / "systemctl",
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$JASPER_TEST_LOG\"\n",
    )

    env = os.environ.copy()
    env.update({
        "JASPER_SYSTEMCTL": str(fake_systemctl),
        "JASPER_TEST_LOG": str(log),
        "ACTION": "remove",
        "SUBSYSTEM": "usb",
        "PRODUCT": "5ac/110a/100",
    })

    result = subprocess.run(
        [str(REPO / "deploy" / "bin" / "jasper-output-hardware-hotplug")],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )

    assert log.read_text(encoding="utf-8").strip() == (
        "--no-block start jasper-audio-hardware-reconcile.service"
    )
    assert "event=audio_hardware_hotplug.reconcile_requested" in result.stderr


@pytest.mark.parametrize(
    ("result", "exit_status", "parked"),
    [
        ("exit-code", "78", True),
        ("exit-code", "1", False),
        ("signal", "KILL", False),
        ("success", "0", False),
        ("exec-condition", "1", False),
    ],
    ids=["config-exit", "crash", "signal", "normal-stop", "exec-condition"],
)
def test_only_a_config_exit_closes_outputds_start_gate(
    tmp_path: Path, result: str, exit_status: str, parked: bool
) -> None:
    """Only exit 78, which RestartPreventExitStatus= holds, is a park
    (ADR-0409)."""
    park = tmp_path / "outputd.park"

    run = _run(FAILURE_RECONCILE, park, SERVICE_RESULT=result, EXIT_STATUS=exit_status)

    assert run.returncode == 0
    assert park.exists() is parked


def test_each_park_is_a_new_file(tmp_path: Path) -> None:
    """The hardware pass opens the gate only for the marker that it found at its start."""
    park = tmp_path / "outputd.park"
    park.touch()
    before = park.stat().st_ino

    _run(FAILURE_RECONCILE, park, SERVICE_RESULT="exit-code", EXIT_STATUS="78")

    assert park.stat().st_ino != before


def test_a_marker_that_cannot_be_written_does_not_fail_the_stop(tmp_path: Path) -> None:
    run = _run(FAILURE_RECONCILE, tmp_path / "absent" / "park",
               SERVICE_RESULT="exit-code", EXIT_STATUS="78")

    assert run.returncode == 0


@pytest.mark.parametrize(
    ("parked", "args", "rc", "calls"),
    [
        (True, (), 0, ["start jasper-audio-hardware-reconcile.service"]),
        (False, (), 0, []),
        (True, ("/run/x.park",), 2, []),
    ],
    ids=["parked", "not-parked", "old-arguments"],
)
def test_unpark_only_starts_the_repair_pass(
    tmp_path: Path, parked: bool, args: tuple[str, ...], rc: int, calls: list[str],
) -> None:
    """The pass opens the gate after its repair; the command never does (ADR-0527)."""
    park = tmp_path / "outputd.park"
    if parked:
        park.touch()
    systemctl, _log = fake_systemctl(tmp_path)

    run = _run(UNPARK, park, *args, JASPER_SYSTEMCTL=str(systemctl),
               JASPER_SYSTEMCTL_LOG=str(tmp_path / "systemctl.log"))

    assert run.returncode == rc, run.stderr
    assert systemctl_log(tmp_path).splitlines() == calls
    assert park.exists() is parked


def test_the_stop_hook_writes_the_marker_that_closes_the_units_start_gate() -> None:
    """A second path would leave the gate open after exit 78, and starts through a
    dependency would then climb into StartLimitAction=reboot."""
    unit = (REPO / "deploy" / "systemd" / "jasper-outputd.service").read_text(encoding="utf-8")
    (condition,) = values_for(unit, "ConditionPathExists")
    marker = condition.removeprefix("!")
    default = f'"${{JASPER_OUTPUTD_RECONCILE_PARK_STATE:-{marker}}}"'

    assert values_for(unit, "ExecStopPost") == (f"-/usr/local/sbin/{FAILURE_RECONCILE.name}",)
    for script in (FAILURE_RECONCILE, UNPARK, HARDWARE_RECONCILE, RECOVER):
        assert default in script.read_text(encoding="utf-8"), script.name
    assert f'"{marker}"' in INSTALL_UNITS.read_text(encoding="utf-8")
    assert park_record.OUTPUTD_PARK_MARKER == marker
    # systemd deletes RuntimeDirectory= at the stop that this marker reports.
    assert not marker.startswith("/run/jasper-outputd/")
