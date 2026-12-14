# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""deploy/bin/jasper-recover against a fake ``systemctl`` on PATH."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from jasper.control import camilla_recover_state

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "bin" / "jasper-recover"
CAMILLA = "jasper-camilla.service"
UPTIME_S = 10_000

# Answers `show` from $FAKE_UNITS/<unit> (key=value lines) and lists the
# units whose ActiveState is failed; logs every other call.
_FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
case "$1" in
    show) cat "$FAKE_UNITS/${!#}" 2>/dev/null ;;
    list-units)
        for f in "$FAKE_UNITS"/*; do
            grep -qx 'ActiveState=failed' "$f" && echo "${f##*/} loaded failed failed x"
        done ;;
    *) printf '%s\n' "$*" >> "$FAKE_CALLS" ;;
esac
exit 0
"""


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("systemctl", _FAKE_SYSTEMCTL),
        ("fuser", "#!/usr/bin/env bash\necho fake-holder\n"),
        ("lsof", "#!/usr/bin/env bash\necho fake-holder\n"),
    ):
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    (tmp_path / "units").mkdir()
    (tmp_path / "dev_snd").mkdir()
    (tmp_path / "dev_snd" / "pcmC0D0p").write_text("")
    (tmp_path / "uptime").write_text(f"{UPTIME_S}.00 1.00\n")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_UNITS": str(tmp_path / "units"),
        "FAKE_CALLS": str(tmp_path / "calls"),
        "JASPER_PARK_DIR": str(tmp_path / "park"),
        "JASPER_PROC_UPTIME": str(tmp_path / "uptime"),
        "JASPER_ASOUND_ROOT": str(tmp_path / "asound"),
        "JASPER_DEV_SND_ROOT": str(tmp_path / "dev_snd"),
        "JASPER_INSTALL_MARKER": str(tmp_path / "install_in_progress"),
    }
    monkeypatch.setenv("JASPER_PARK_DIR", env["JASPER_PARK_DIR"])
    return Box(tmp_path, env)


class Box:
    def __init__(self, root: Path, env: dict[str, str]) -> None:
        self.root = root
        self.env = env

    def unit(self, name: str, state: str, *, status: int = 1,
             type_: str = "simple", active_for_s: int = 0) -> None:
        enter_us = (UPTIME_S - active_for_s) * 1_000_000
        (self.root / "units" / name).write_text(
            f"ActiveState={state}\nResult=exit-code\nExecMainStatus={status}\n"
            f"Type={type_}\nActiveEnterTimestampMonotonic={enter_us}\n"
        )

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [str(SCRIPT), *args], env=self.env, capture_output=True,
            text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result

    def calls(self) -> list[str]:
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def starts(self) -> list[str]:
        return [c for c in self.calls() if c.startswith("start")]

    def record(self, unit: str) -> dict | None:
        path = self.root / "park" / f"{unit}.json"
        return json.loads(path.read_text()) if path.exists() else None


def test_edge_ignores_a_crash_the_restart_burst_absorbs(box: Box):
    box.unit(CAMILLA, "activating")

    result = box.run(CAMILLA)

    assert box.record(CAMILLA) is None
    assert box.calls() == []
    assert "event=recovery" not in result.stderr


def test_edge_records_a_failed_unit_with_its_evidence_and_never_starts(box: Box):
    box.unit(CAMILLA, "failed", status=1)

    result = box.run(CAMILLA)

    record = box.record(CAMILLA)
    assert record is not None
    assert {k: record[k] for k in ("unit", "result", "exit_status", "kind", "retries")} == {
        "unit": CAMILLA, "result": "exit-code", "exit_status": 1,
        "kind": "crash", "retries": 0,
    }
    assert f"event=recovery.parked unit={CAMILLA} result=exit-code exit=1" in result.stderr
    assert f"event=recovery.evidence unit={CAMILLA} label=fuser line=fake-holder" in result.stderr
    assert box.starts() == []


def test_sweep_records_and_starts_a_failed_unit(box: Box):
    box.unit("jasper-mux.service", "failed")

    result = box.run("--sweep")
    box.run("--sweep")

    assert box.starts() == ["start --no-block -- jasper-mux.service"] * 2
    assert box.record("jasper-mux.service")["retries"] == 2
    assert result.stderr.count("event=recovery.parked") == 1
    assert "event=recovery.retry unit=jasper-mux.service retries=1" in result.stderr
    # The class action belongs to CamillaDSP only.
    assert "event=recovery.evidence" not in result.stderr


@pytest.mark.parametrize("status", [78, 66])
def test_a_deliberate_park_is_recorded_and_never_started(box: Box, status: int):
    box.unit("jasper-fanin.service", "failed", status=status)

    box.run("--sweep")
    box.run("--sweep")

    assert box.record("jasper-fanin.service")["kind"] == "deliberate"
    assert box.starts() == []


@pytest.mark.parametrize(
    ("unit", "type_", "swept"),
    [
        ("jasper-aec-commission.service", "oneshot", False),
        ("jasper-source-intent-reconcile.service", "oneshot", True),
        ("shairport-sync.service", "simple", True),
        ("ssh.service", "simple", False),
        ("jasper-recover@jasper-camilla.service.service", "oneshot", False),
    ],
)
def test_sweep_owns_only_its_listed_units(box: Box, unit: str, type_: str, swept: bool):
    box.unit(unit, "failed", type_=type_)

    box.run("--sweep")

    assert bool(box.starts()) is swept
    assert (box.record(unit) is not None) is swept


@pytest.mark.parametrize(("active_for_s", "retired"), [(60, True), (59, False)])
def test_sweep_retires_the_record_of_a_unit_active_for_a_minute(
    box: Box, active_for_s: int, retired: bool,
):
    box.unit("jasper-mux.service", "failed")
    box.run("--sweep")
    box.unit("jasper-mux.service", "active", active_for_s=active_for_s)

    result = box.run("--sweep")

    assert (box.record("jasper-mux.service") is None) is retired
    assert ("event=recovery.recovered unit=jasper-mux.service" in result.stderr) is retired


def test_sweep_waits_out_an_install(box: Box):
    box.unit("jasper-mux.service", "failed")
    (box.root / "install_in_progress").write_text("")

    box.run("--sweep")

    assert box.calls() == []
    assert box.record("jasper-mux.service") is None


@pytest.mark.parametrize(
    ("status", "reason"), [(1, "crash"), (78, "deliberate")],
)
def test_reader_reads_what_the_hook_wrote(box: Box, status: int, reason: str):
    assert camilla_recover_state.snapshot()["status"] == "absent"
    box.unit(CAMILLA, "failed", status=status)
    box.run(CAMILLA)

    state = camilla_recover_state.snapshot()

    assert (state["status"], state["parked"], state["reason"]) == ("present", True, reason)
    assert isinstance(state["parked_at"], float | int)


def test_reader_does_not_trust_a_partial_record(box: Box):
    (box.root / "park").mkdir()
    (box.root / "park" / f"{CAMILLA}.json").write_text('{"unit":"x"')

    assert camilla_recover_state.snapshot()["status"] == "unintelligible"
