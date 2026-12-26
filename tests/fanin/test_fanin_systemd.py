# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.systemd_unit_helpers import (
    assignments_for as _assignments_for,
    value_for as _value_for,
    values_for as _values_for,
)


REPO = Path(__file__).resolve().parents[2]
UNIT_PATH = REPO / "deploy" / "systemd" / "jasper-fanin.service"


def _read_unit() -> str:
    return UNIT_PATH.read_text()


def test_unit_file_exists():
    assert UNIT_PATH.exists(), (
        f"jasper-fanin.service missing at {UNIT_PATH}. "
        f"install.sh's install_systemd_units block needs this file."
    )


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        # systemd ignores READY=1 and WATCHDOG=1 under Type=simple.
        pytest.param("Type", "notify", id="type_notify_for_sd_notify_contract"),
        pytest.param("WatchdogSec", "30s", id="watchdog_sec_set"),
        pytest.param(
            "OOMScoreAdjust",
            "-800",
            id="oom_score_adj_between_camilla_and_aec_bridge",
        ),
        # This slice has MemorySwapMax=0, so zram never delays the work loop.
        pytest.param("Slice", "jts-audio.slice", id="slice_assignment"),
    ],
)
def test_unit_field_value(key, expected):
    unit = _read_unit()
    val = _value_for(unit, key)
    assert val == expected, (
        f"jasper-fanin.service must declare {key}={expected}. Got {val!r}"
    )


def test_sched_fifo_and_mlockall_settings():
    """mlockall fails under systemd's default RLIMIT_MEMLOCK."""
    unit = _read_unit()
    assert _value_for(unit, "CPUSchedulingPolicy") == "fifo"
    assert _value_for(unit, "CPUSchedulingPriority") == "30"
    assert _value_for(unit, "LimitMEMLOCK") == "infinity"


def test_rt_runtime_bounded_by_limit_rttime():
    unit = _read_unit()
    assert _value_for(unit, "CPUSchedulingPolicy") == "fifo"
    assert _value_for(unit, "LimitRTTIME") == "200000"


def test_runtime_directory():
    unit = _read_unit()
    values = _values_for(unit, "RuntimeDirectory")
    assert values == ("jasper-fanin",), (
        f"jasper-fanin.service must declare RuntimeDirectory=jasper-fanin "
        f"so /run/jasper-fanin/ is auto-managed. Got {values!r}"
    )


def test_environment_files():
    """A `-` before the path makes the file optional."""
    unit = _read_unit()
    env_files = [
        line.strip().split("=", 1)[1]
        for line in unit.splitlines()
        if line.strip().startswith("EnvironmentFile=")
    ]
    assert "/etc/jasper/jasper.env" in env_files, (
        "jasper-fanin.service must source /etc/jasper/jasper.env"
    )
    assert any(
        ef.startswith("-") and "fanin.env" in ef for ef in env_files
    ), "jasper-fanin.service must reference an optional fanin.env wizard file"


def test_no_inline_environment_overrides_the_operator_env_file():
    """An `Environment=` line would win over /etc/jasper/jasper.env, which the
    operator edits. The daemon has its own defaults."""
    assert _values_for(_read_unit(), "Environment") == ()


def test_exec_start_points_at_installed_binary():
    unit = _read_unit()
    commands = _assignments_for(unit, "ExecStart")
    assert commands == ("/opt/jasper/bin/jasper-fanin",), (
        f"jasper-fanin.service ExecStart must be "
        f"/opt/jasper/bin/jasper-fanin (matches install.sh's "
        f"build_install_jasper_fanin destination). Got {commands!r}"
    )


def test_combo_gated_pitch_neutralize_exec_stop_post():
    """SIGKILL, the OOM killer and the watchdog skip the daemon's own reset of the
    gadget's "Capture Pitch 1000000" control, so the unit must do it."""
    unit = _read_unit()
    commands = _assignments_for(unit, "ExecStopPost")
    assert len(commands) == 1, (
        "jasper-fanin.service must carry an ExecStopPost pitch-neutralize belt "
        "for the combo-mode host-clock (C6)."
    )
    val = commands[0]
    # The leading `-` means that a failure does not fail the stop.
    assert val.startswith("-"), (
        "the ExecStopPost must be best-effort (leading `-`) so a missing gadget "
        f"card can't fail the unit stop. Got {val!r}"
    )
    assert val.lstrip("-").strip() == "/usr/local/sbin/jasper-fanin-pitch-neutralize", (
        "the ExecStopPost must invoke the shipped helper "
        "/usr/local/sbin/jasper-fanin-pitch-neutralize (installed by install.sh), "
        f"not an inline sh -c with %-expansion. Got {val!r}"
    )


def test_exec_stop_post_has_no_bare_percent_specifier_collision():
    """systemd reads `%` as the start of a specifier, so a shell expansion such as
    `${card%%,*}` breaks the line."""
    unit = _read_unit()
    for line in unit.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip() not in ("ExecStopPost", "ExecStartPost", "ExecStartPre"):
            continue
    # Helper scripts hold the shell logic, so no line needs a `%` at all.
        assert "%" not in value, (
            "an Exec* line carries a bare '%' — systemd treats it as a specifier "
            "escape (defect E). Move the shell logic into a shipped deploy/bin/ "
            f"helper instead. Offending line: {stripped!r}"
        )


_EXEC_KEYS = (
    "ExecStart",
    "ExecStartPre",
    "ExecStartPost",
    "ExecStop",
    "ExecStopPost",
    "ExecReload",
    "ExecCondition",
)


def _shipped_unit_files() -> list[Path]:
    systemd = REPO / "deploy"
    units = sorted(systemd.rglob("*.service"))
    dropins = sorted(systemd.rglob("*.service.d/*.conf"))
    return units + dropins


def test_no_shipped_unit_has_shell_param_expansion_in_exec():
    """See the test above; this one reads every shipped unit and drop-in."""
    # A systemd specifier never stands inside ${...}.
    shell_expansion_with_percent = re.compile(r"\$\{[^}]*%[^}]*\}")
    offenders: list[str] = []
    files = _shipped_unit_files()
    assert files, "expected to find shipped unit files under deploy/"
    for path in files:
        for raw in path.read_text().splitlines():
            stripped = raw.strip()
            if stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            if key.strip() not in _EXEC_KEYS:
                continue
            if shell_expansion_with_percent.search(value):
                offenders.append(f"{path.relative_to(REPO)}: {stripped!r}")
    assert not offenders, (
        "shipped unit Exec* line(s) carry a shell '%' parameter expansion that "
        "systemd mis-reads as a specifier escape (defect E). Move the shell logic "
        "into a deploy/bin/ helper (see jasper-fanin-pitch-neutralize). Offenders:\n"
        + "\n".join(offenders)
    )


def test_hardening_directives_present():
    unit = _read_unit()
    assert _value_for(unit, "NoNewPrivileges") == "true"
    assert _value_for(unit, "ProtectSystem") == "full"
    assert _value_for(unit, "ProtectHome") == "read-only"
    assert _value_for(unit, "PrivateTmp") == "true"


def test_read_write_paths_include_jasper_state_dirs():
    """/var/lib/jasper holds the assistant volume reference, /run/jasper-fanin the
    socket."""
    unit = _read_unit()
    rwp_lines = [
        line.strip().split("=", 1)[1]
        for line in unit.splitlines()
        if line.strip().startswith("ReadWritePaths=")
    ]
    assert rwp_lines, "jasper-fanin.service must declare ReadWritePaths"
    rwp_combined = " ".join(rwp_lines)
    assert "/var/lib/jasper" in rwp_combined, (
        "ReadWritePaths must include /var/lib/jasper "
        "(for assistant_volume_reference.json writes)"
    )
    assert "/run/jasper-fanin" in rwp_combined, (
        "ReadWritePaths must include /run/jasper-fanin "
        "(for the UDS socket; redundant with RuntimeDirectory "
        "but explicit for ProtectSystem=full)"
    )


def test_install_target_is_multi_user():
    unit = _read_unit()
    assert _values_for(unit, "WantedBy") == ("multi-user.target",)


def test_fanin_starts_before_hot_path_consumers():
    """Camilla and the renderers open the graph that fan-in makes."""
    unit = _read_unit()
    before = _values_for(unit, "Before")
    assert before
    for dep in (
        "jasper-camilla.service",
        "shairport-sync.service",
        "librespot.service",
        "bluealsa-aplay.service",
        "jasper-usbsink.service",
        "jasper-aec-bridge.service",
    ):
        assert dep in before
