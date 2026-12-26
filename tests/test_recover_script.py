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

from jasper.platform import park_record
from tests._log_events import stderr_events
from tests.systemd_unit_helpers import values_for

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "bin" / "jasper-recover"
CAMILLA = "jasper-camilla.service"
OUTPUTD = "jasper-outputd.service"
VOICE = "jasper-voice.service"
BRIDGE = "jasper-aec-bridge.service"
HARDWARE_PASS = "jasper-audio-hardware-reconcile.service"
PARK_CUE = "park voice_assets_missing"
MUX = "jasper-mux.service"
UPTIME_S = 10_000

# Answers `show` from $FAKE_UNITS/<unit> (key=value lines), lists the units
# whose ActiveState is failed, and logs every other call. `start` exits with
# $FAKE_UNITS/<unit>.rc when that file exists. A `restart` brings up every
# inactive unit, as a CamillaDSP restart does through its Wants=.
_FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
unit="${!#}"
case "$1" in
    show) cat "$FAKE_UNITS/$unit" 2>/dev/null ;;
    list-units)
        for f in "$FAKE_UNITS"/*; do
            grep -qx 'ActiveState=failed' "$f" 2>/dev/null && echo "${f##*/} loaded failed failed x"
        done ;;
    *) printf '%s\n' "$*" >> "$FAKE_CALLS"
       [[ "$1" == restart ]] && perl -pi -e 's/^ActiveState=inactive/ActiveState=active/' "$FAKE_UNITS"/*
       [[ "$1" == start && -f "$FAKE_UNITS/$unit.rc" ]] && exit "$(<"$FAKE_UNITS/$unit.rc")" ;;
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
        # macOS has neither; the Pi has both (util-linux, coreutils).
        ("flock", "#!/usr/bin/env bash\nexit 0\n"),
        ("timeout", '#!/usr/bin/env bash\nshift\nexec "$@"\n'),
        ("jasper-cues", '#!/usr/bin/env bash\necho "$*" >> "$FAKE_CUES"\n'
                        'exit "${FAKE_CUE_RC:-0}"\n'),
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
        "FAKE_CUES": str(tmp_path / "cues"),
        "JASPER_PARK_DIR": str(tmp_path / "park"),
        "JASPER_PROC_UPTIME": str(tmp_path / "uptime"),
        "JASPER_ASOUND_ROOT": str(tmp_path / "asound"),
        "JASPER_DEV_SND_ROOT": str(tmp_path / "dev_snd"),
        "JASPER_INSTALL_IN_PROGRESS_MARKER": str(tmp_path / "install_in_progress"),
        "JASPER_CAMILLA_TOPOLOGY_GATE_STATE": str(tmp_path / "topology_gate"),
        "JASPER_OUTPUTD_RECONCILE_PARK_STATE": str(tmp_path / "outputd_park"),
        "JASPER_OUTPUTD_ENV_FILE": str(tmp_path / "outputd.env"),
    }
    monkeypatch.setenv("JASPER_PARK_DIR", env["JASPER_PARK_DIR"])
    return Box(tmp_path, env)


class Box:
    def __init__(self, root: Path, env: dict[str, str]) -> None:
        self.root = root
        self.env = env

    def unit(self, name: str, state: str, *, status: int = 1,
             type_: str = "simple", active_for_s: int = 0, load: str = "loaded",
             fragment: str | None = None, dropins: str = "",
             start_rc: int | None = None, result: str = "exit-code",
             stopped_for_s: int = 0, sub: str = "", enabled: str = "enabled") -> None:
        enter_us = (UPTIME_S - active_for_s) * 1_000_000
        stop_us = (UPTIME_S - stopped_for_s) * 1_000_000
        if fragment is None:
            fragment = f"/etc/systemd/system/{name}"
        (self.root / "units" / name).write_text(
            f"ActiveState={state}\nResult={result}\nExecMainStatus={status}\n"
            f"Type={type_}\nActiveEnterTimestampMonotonic={enter_us}\n"
            f"LoadState={load}\nFragmentPath={fragment}\nDropInPaths={dropins}\n"
            f"InactiveEnterTimestampMonotonic={stop_us}\nSubState={sub}\n"
            f"UnitFileState={enabled}\n"
        )
        if start_rc is not None:
            (self.root / "units" / f"{name}.rc").write_text(str(start_rc))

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

    def cues(self) -> list[str]:
        path = self.root / "cues"
        return path.read_text().splitlines() if path.exists() else []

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
    box.unit(MUX, "failed")

    result = box.run("--sweep")
    box.run("--sweep")

    assert box.starts() == [f"start -- {MUX}"] * 2
    assert box.record(MUX)["retries"] == 2
    assert result.stderr.count("event=recovery.parked") == 1
    assert f"event=recovery.retry unit={MUX} retries=1" in result.stderr
    # The class action belongs to CamillaDSP only.
    assert "event=recovery.evidence" not in result.stderr


@pytest.mark.parametrize(("rc", "counted"), [(124, True), (1, False)])
def test_a_refused_start_is_not_counted(box: Box, rc: int, counted: bool):
    box.unit(MUX, "failed", start_rc=rc)

    result = box.run("--sweep")

    assert box.record(MUX)["retries"] == int(counted)
    assert (f"event=recovery.retry_refused unit={MUX} rc={rc}" in result.stderr) is not counted


@pytest.mark.parametrize("status", [78, 66])
def test_a_deliberate_park_is_recorded_and_never_started(box: Box, status: int):
    box.unit("jasper-fanin.service", "failed", status=status)

    box.run("--sweep")
    box.run("--sweep")

    assert box.record("jasper-fanin.service")["kind"] == "deliberate"
    assert box.starts() == []


@pytest.mark.parametrize(
    ("first", "then", "kind", "started"),
    [(1, 66, "deliberate", False), (66, 1, "crash", True)],
    ids=["crash-then-no-input", "no-input-then-crash"],
)
def test_the_kind_follows_the_current_exit(
    box: Box, first: int, then: int, kind: str, started: bool,
):
    box.unit(MUX, "failed", status=first)
    box.run("--sweep")
    starts_before = len(box.starts())
    box.unit(MUX, "failed", status=then)

    result = box.run("--sweep")

    record = box.record(MUX)
    assert (record["kind"], record["exit_status"]) == (kind, then)
    assert f"event=recovery.parked unit={MUX}" in result.stderr
    assert (len(box.starts()) > starts_before) is started


def test_an_unusable_park_dir_does_not_stop_recovery(box: Box):
    (box.root / "park").write_text("not a directory")
    box.unit(MUX, "failed")
    box.unit("jasper-input.service", "failed")

    result = box.run("--sweep")

    assert len(box.starts()) == 2
    assert result.stderr.count("event=recovery.record_write_failed") == 1


@pytest.mark.parametrize("sign", ["marker", "unit"])
def test_sweep_waits_out_an_install(box: Box, sign: str):
    box.unit(MUX, "failed")
    _stopped_core(box)
    if sign == "marker":
        (box.root / "install_in_progress").write_text("")
    else:
        box.unit("jts-install.service", "active", sub="running")

    result = box.run("--sweep")

    assert box.calls() == []
    assert "event=recovery.sweep_skipped reason=install_in_progress" in result.stderr


@pytest.mark.parametrize(
    ("unit", "fields", "swept"),
    [
        ("jasper-aec-commission.service", {"type_": "oneshot"}, False),
        ("jasper-source-intent-reconcile.service", {"type_": "oneshot"}, True),
        ("jasper-aec-reconcile.service", {"type_": "oneshot"}, True),
        # 143: the pass's own exit on systemd's TimeoutStartSec= SIGTERM.
        (HARDWARE_PASS, {"type_": "oneshot", "status": 143}, True),
        ("jasper-dac-init.service", {"type_": "oneshot"}, True),
        ("jasper-recover@jasper-camilla.service.service", {}, False),
        ("jasper-recover.service", {}, False),
        ("jasper-recoverx.service", {}, True),
        ("bluetooth.service", {"fragment": "/usr/lib/systemd/system/bluetooth.service",
                               "dropins": "/etc/systemd/system/bluetooth.service.d/jts.conf"}, True),
        ("cron.service", {"fragment": "/usr/lib/systemd/system/cron.service"}, False),
        ("jasper-retired.service", {"load": "not-found", "fragment": ""}, False),
        ("jasper-masked.service", {"load": "masked"}, False),
    ],
)
def test_sweep_owns_only_units_this_install_placed(
    box: Box, unit: str, fields: dict, swept: bool,
):
    box.unit(unit, "failed", **fields)

    box.run("--sweep")

    assert bool(box.starts()) is swept
    assert (box.record(unit) is not None) is swept


@pytest.mark.parametrize(("active_for_s", "retired"), [(60, True), (59, False)])
def test_sweep_retires_the_record_of_a_unit_active_for_a_minute(
    box: Box, active_for_s: int, retired: bool,
):
    box.unit(MUX, "failed")
    box.run("--sweep")
    box.unit(MUX, "active", active_for_s=active_for_s)

    result = box.run("--sweep")

    assert (box.record(MUX) is None) is retired
    assert (f"event=recovery.recovered unit={MUX}" in result.stderr) is retired


@pytest.mark.parametrize(
    ("state", "result", "retired"),
    [("inactive", "success", True), ("inactive", "exec-condition", True),
     ("activating", "success", False), ("inactive", "signal", False)],
)
def test_sweep_retires_the_record_of_a_oneshot_after_a_good_pass(
    box: Box, state: str, result: str, retired: bool,
):
    unit = "jasper-aec-reconcile.service"
    box.unit(unit, "failed", type_="oneshot", result="oom-kill")
    box.run("--sweep")
    box.unit(unit, state, type_="oneshot", result=result)

    run = box.run("--sweep")

    assert (box.record(unit) is None) is retired
    assert (f"event=recovery.recovered unit={unit}" in run.stderr) is retired


def _stopped_core(box: Box, *, camilla: str = "active", outputd: str = "inactive",
                  stopped_for_s: int = 180, enabled: str = "enabled") -> None:
    for unit, state in ((CAMILLA, camilla), (OUTPUTD, outputd)):
        box.unit(unit, state, status=0, result="success",
                 stopped_for_s=stopped_for_s, enabled=enabled)


@pytest.mark.parametrize(
    ("camilla", "outputd", "unit"),
    [("active", "inactive", OUTPUTD), ("inactive", "active", CAMILLA),
     ("inactive", "inactive", OUTPUTD)],
)
def test_a_cleanly_stopped_core_unit_is_started_through_camilla(
    box: Box, camilla: str, outputd: str, unit: str,
):
    _stopped_core(box, camilla=camilla, outputd=outputd)

    result = box.run("--sweep")

    assert box.calls() == [f"restart -- {CAMILLA}"]
    assert [e["unit"] for e in stderr_events(result.stderr, "recovery.retry")] == [unit]
    assert park_record.recovery_counts().retried == 1


@pytest.mark.parametrize("hold", [
    "just_stopped", "disabled", "running", "topology_gate",
])
def test_a_core_unit_that_is_down_on_purpose_stays_down(box: Box, hold: str):
    _stopped_core(
        box, camilla="inactive",
        stopped_for_s=179 if hold == "just_stopped" else 3600,
        enabled="disabled" if hold == "disabled" else "enabled",
    )
    if hold == "running":
        _stopped_core(box, outputd="active")
    elif hold == "topology_gate":
        (box.root / hold).write_text("reason=x\n")

    box.run("--sweep")

    assert box.calls() == []


def test_a_parked_outputd_keeps_its_record_after_a_reset(box: Box):
    """reset-failed takes the unit off the list of failed units and keeps its last exit.
    The start gate stays closed."""
    _stopped_core(box, camilla="inactive", stopped_for_s=3600)
    box.unit(OUTPUTD, "inactive", status=78, result="success", stopped_for_s=3600)
    (box.root / "outputd_park").touch()

    parked = [stderr_events(box.run("--sweep").stderr, "recovery.parked") for _ in range(2)]

    assert [[e["unit"] for e in events] for events in parked] == [[OUTPUTD], []]
    assert (box.record(OUTPUTD)["kind"], box.record(OUTPUTD)["exit_status"]) == ("deliberate", 78)
    assert box.calls() == []


@pytest.mark.parametrize(
    ("state", "status", "calls"),
    [("inactive", 0, [f"--no-block start -- {HARDWARE_PASS}"]),
     ("activating", 0, []),
     ("failed", 1, [f"start -- {HARDWARE_PASS}"]),
     ("failed", 78, [])],
)
def test_without_a_dac_the_sweep_asks_only_for_the_hardware_pass(
    box: Box, state: str, status: int, calls: list[str],
):
    """A card that comes back while the pass that parks the output still runs gets no
    pass of its own: its start merges into the running oneshot."""
    _stopped_core(box, camilla="inactive", stopped_for_s=3600)
    (box.root / "outputd.env").write_text("JASPER_OUTPUTD_BACKEND=fake\n")
    box.unit(HARDWARE_PASS, state, type_="oneshot", status=status)

    box.run("--sweep")

    assert box.calls() == calls


def test_open_parks_and_counts_follow_a_park_through_recovery(box: Box):
    assert park_record.open_parks() == []
    assert park_record.recovery_counts() == park_record.RecoveryCounts()
    box.unit(MUX, "failed")
    box.run("--sweep")
    box.run("--sweep")
    (box.root / "park" / f"{CAMILLA}.json").write_text('{"unit":"x"')

    assert park_record.open_parks() == [
        park_record.OpenPark(unit=CAMILLA, status="unintelligible"),
        park_record.OpenPark(unit=MUX, status="present", kind="crash",
                             parked_utc=box.record(MUX)["parked_utc"], retries=2, cue="none"),
    ]
    box.unit(MUX, "active", active_for_s=60)
    box.run("--sweep")

    assert [p.unit for p in park_record.open_parks()] == [CAMILLA]
    assert park_record.recovery_counts() == park_record.RecoveryCounts(
        parked=1, retried=2, recovered=1,
    )


def test_sweep_drops_the_record_of_a_retired_unit(box: Box):
    box.unit(MUX, "failed")
    box.run("--sweep")
    box.unit(MUX, "inactive", load="not-found", fragment="")

    result = box.run("--sweep")

    assert box.record(MUX) is None
    assert f"event=recovery.record_dropped unit={MUX} reason=not_loaded" in result.stderr


@pytest.mark.parametrize(
    ("status", "reason"), [(1, "crash"), (78, "deliberate")],
)
def test_reader_reads_what_the_hook_wrote(box: Box, status: int, reason: str):
    assert park_record.read_unit(CAMILLA)["status"] == "absent"
    box.unit(CAMILLA, "failed", status=status)
    box.run(CAMILLA)

    record = park_record.read_unit(CAMILLA)

    assert (record["status"], record["parked"], record["kind"]) == ("present", True, reason)


def test_reader_parses_an_escaped_instance_name(box: Box):
    unit = "jasper-check@a\\x2db.service"
    box.unit(unit, "failed")

    box.run("--sweep")

    record = park_record.read_unit(unit)
    assert (record["status"], record["unit"]) == ("present", unit)


def test_reader_does_not_trust_a_partial_record(box: Box):
    (box.root / "park").mkdir()
    (box.root / "park" / f"{CAMILLA}.json").write_text('{"unit":"x"')

    assert park_record.read_unit(CAMILLA)["status"] == "unintelligible"


@pytest.mark.parametrize("unit", [VOICE, BRIDGE])
def test_a_deaf_park_plays_the_park_cue_once_per_park(box: Box, unit: str):
    # Every crash the burst absorbs fires the hook too; only `failed` parks.
    box.unit(unit, "activating")
    box.run(unit)
    assert box.cues() == []

    box.unit(unit, "failed")
    box.run(unit)
    box.run("--sweep")
    box.run("--sweep")
    assert box.cues() == [PARK_CUE]
    assert (box.record(unit)["retries"], box.record(unit)["cue"]) == (2, "played")

    # Up for a minute retires the park; the next spent burst is a new park.
    box.unit(unit, "active", active_for_s=60)
    box.run("--sweep")
    box.unit(unit, "failed")
    box.run(unit)
    assert box.cues() == [PARK_CUE] * 2


@pytest.mark.parametrize("unit", [VOICE, BRIDGE])
@pytest.mark.parametrize(
    ("state", "status"), [("inactive", 66), ("inactive", 78), ("failed", 66), ("failed", 78)],
)
def test_a_deliberate_deaf_park_is_silent(box: Box, unit: str, state: str, status: int):
    # SuccessExitStatus=66 78 leaves the unit inactive, so no hook fires and
    # the sweep skips it; a failed unit with those exits is still deliberate.
    box.unit(unit, state, status=status)

    box.run(unit)
    box.run("--sweep")

    assert box.cues() == []
    assert box.starts() == []


def test_a_failed_cue_never_blocks_the_retry(box: Box):
    box.env["FAKE_CUE_RC"] = "124"
    box.unit(VOICE, "failed")

    result = box.run("--sweep")

    assert f"event=recovery.cue_failed unit={VOICE} rc=124 cue=owed" in result.stderr
    assert box.starts() == [f"start -- {VOICE}"]


def test_an_owed_cue_plays_on_the_next_sweep_exactly_once(box: Box):
    box.env["FAKE_CUE_RC"] = "1"
    box.unit(BRIDGE, "failed")
    box.run(BRIDGE)
    assert box.record(BRIDGE)["cue"] == "owed"

    box.env["FAKE_CUE_RC"] = "0"
    box.run("--sweep")
    box.run("--sweep")

    assert box.cues() == [PARK_CUE] * 2  # the failed try, then the one that played
    assert box.record(BRIDGE)["cue"] == "played"


def test_a_cue_a_measurement_hold_defers_stays_owed_then_plays_once(box: Box):
    box.env["FAKE_CUE_RC"] = "75"  # jasper-cues park: deferred by a live hold
    box.unit(VOICE, "failed")
    box.run(VOICE)
    result = box.run("--sweep")

    assert stderr_events(result.stderr, "recovery.cue_deferred") == [
        {"unit": VOICE, "reason": "measurement_hold", "cue": "owed"},
    ]
    assert box.record(VOICE)["cue"] == "owed"
    assert len(box.starts()) == 1

    box.env["FAKE_CUE_RC"] = "0"
    box.run("--sweep")
    box.run("--sweep")

    assert box.cues() == [PARK_CUE] * 3  # two deferred asks, then the one that played
    assert box.record(VOICE)["cue"] == "played"


def test_an_edge_without_the_lock_leaves_the_park_to_the_sweep(box: Box):
    flock = box.root / "bin" / "flock"
    flock.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    box.unit(VOICE, "failed")

    result = box.run(VOICE)

    assert f"event=recovery.edge_skipped unit={VOICE} reason=lock_unavailable" in result.stderr
    assert box.cues() == []
    assert box.record(VOICE) is None


@pytest.mark.parametrize(
    ("unit", "hook"),
    [
        (CAMILLA, ("jasper-recover@%n.service",)),
        (VOICE, ("jasper-recover@%n.service",)),
        (BRIDGE, ("jasper-recover@%n.service",)),
        ("jasper-control.service", ()),
    ],
)
def test_only_a_unit_with_a_class_action_carries_the_hook(unit: str, hook: tuple):
    text = (ROOT / "deploy" / "systemd" / unit).read_text(encoding="utf-8")

    assert values_for(text, "OnFailure") == hook
    assert values_for(text, "StartLimitAction") == ("none",)


def test_a_failed_record_rewrite_does_not_replay_the_cue(box: Box):
    box.unit(VOICE, "failed")
    box.run(VOICE)
    park_dir = box.root / "park"
    park_dir.chmod(0o555)
    try:
        box.run("--sweep")
        box.run("--sweep")
    finally:
        park_dir.chmod(0o755)

    assert box.cues() == [PARK_CUE]
    assert len(box.starts()) == 2
