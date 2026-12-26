# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from jasper.control import system_supervisor
from jasper.platform import restart_broker
from jasper.control.system_supervisor import (
    SystemSupervisor,
    _read_reboot_state,
)
from tests._log_events import event_fields, event_records


class _FakeSupervisor(SystemSupervisor):
    def __init__(self, **kw) -> None:
        # A temp path for each instance keeps the tests off the real /var/lib/jasper.
        kw.setdefault(
            "reboot_state_path",
            Path(tempfile.gettempdir())
            / f"jts-test-supervisor-reboot-{uuid.uuid4().hex}.json",
        )
        super().__init__(
            interval_sec=0.0,
            jitter_sec=0.0,
            cold_start_sec=0.0,
            **kw,
        )
        # One (spawn, loadavg) tuple per tick. None means that all probes pass; an exception value
        # makes its probe raise.
        self.probe_results: list = []
        self.reboot_calls = 0
        self.now: float = 0.0
        self._current_tick = None

    def _pop_results(self) -> tuple:
        if not self.probe_results:
            raise AssertionError(
                "_FakeSupervisor.probe_results exhausted — test "
                "under-scripted; each _tick consumes one entry"
            )
        result = self.probe_results.pop(0)
        if result is None:
            return (True, True)
        return result

    async def _run_all_probes(self) -> tuple[bool, str | None]:
        self._current_tick = self._pop_results()
        try:
            return await super()._run_all_probes()
        finally:
            self._current_tick = None

    async def probe_spawn(self) -> bool:
        v = self._current_tick[0]
        if isinstance(v, BaseException):
            raise v
        return v

    async def probe_loadavg(self) -> bool:
        v = self._current_tick[1]
        if isinstance(v, BaseException):
            raise v
        return v

    async def reboot_system(self) -> None:
        self.reboot_calls += 1

    def _now(self) -> float:
        return self.now


async def test_reboot_system_goes_through_the_restart_broker(tmp_path):
    """The recovery reboot and the /system button share one audited systemctl door."""
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_manage_units(*units, verb="restart", **_kw):
        calls.append((verb, units))
        return {"ok": True}

    sup = SystemSupervisor(reboot_state_path=tmp_path / "reboot.json")
    with patch.object(restart_broker, "manage_units", fake_manage_units):
        await sup.reboot_system()

    assert calls == [("reboot", ())]


async def test_reboot_system_raises_when_the_broker_refuses(tmp_path):
    """`_handle_wedge` logs `system_supervisor.reboot_failed` only if this raises."""
    sup = SystemSupervisor(reboot_state_path=tmp_path / "reboot.json")
    with patch.object(
        restart_broker, "manage_units",
        lambda *u, **kw: {"ok": False, "error": "denied"},
    ):
        with pytest.raises(RuntimeError):
            await sup.reboot_system()


async def test_all_probes_pass_keeps_counter_zero():
    sup = _FakeSupervisor()
    sup.probe_results = [None, None, None]
    for _ in range(3):
        await sup._tick()
    assert sup.consecutive_failures == 0
    assert sup.reboot_calls == 0
    assert sup.last_probe_ok is True
    assert sup.last_failed_probe is None


async def test_three_consecutive_failures_trigger_one_reboot():
    sup = _FakeSupervisor()
    sup.probe_results = [(False, True)] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 1
    assert sup.consecutive_failures == 0
    assert sup.reboot_count == 1
    assert sup.last_reboot_at is not None
    pending = json.loads(Path(os.environ["JASPER_REBOOT_RECORD_DIR"], "reboot_record.json").read_text())
    assert (pending["cause"], pending["detail"]) == ("supervisor", "spawn")


async def test_reboot_failed_is_logged_when_reboot_system_raises(caplog):
    sup = _FakeSupervisor()

    async def _raising_reboot() -> None:
        raise RuntimeError("restart broker refused reboot: {'ok': False}")

    sup.reboot_system = _raising_reboot
    sup.probe_results = [(False, True)] * 3
    with caplog.at_level("ERROR", logger="jasper.control.system_supervisor"):
        for _ in range(3):
            await sup._tick()
    assert event_records(caplog, "system_supervisor.reboot_failed")
    assert not Path(os.environ["JASPER_REBOOT_RECORD_DIR"], "reboot_record.json").exists()


async def test_recovery_before_threshold_resets_counter():
    sup = _FakeSupervisor()
    sup.probe_results = [
        (False, True),
        (False, True),
        (True, True),
    ]
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 0
    assert sup.consecutive_failures == 0


@pytest.mark.parametrize("failed_probe", ["spawn", "loadavg"])
@pytest.mark.parametrize("failure", [False, OSError(), asyncio.CancelledError()])
async def test_probe_failure_attribution_and_cancellation(failed_probe, failure):
    sup = _FakeSupervisor()
    probes = ["spawn", "loadavg"]
    index = probes.index(failed_probe)
    outcomes = [True] * index + [failure] + [asyncio.CancelledError()] * (1 - index)
    sup.probe_results = [outcomes] * 3
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await sup._tick()
        assert sup.consecutive_failures == sup.reboot_calls == 0
        assert sup.last_failed_probe is None
    else:
        for _ in range(3):
            await sup._tick()
        assert sup.last_failed_probe == failed_probe
        assert sup.reboot_calls == 1


async def test_rate_limit_blocks_second_reboot_in_window():
    sup = _FakeSupervisor(rate_limit_sec=60.0)
    sup.probe_results = [(False, True)] * 6
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 1
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 1
    assert sup.suppressed_count >= 1


async def test_rate_limit_lifts_after_window():
    sup = _FakeSupervisor(rate_limit_sec=10.0)
    sup.probe_results = [(False, True)] * 6
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 1
    sup.now += 11.0
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 2


async def test_reboot_window_survives_simulated_reboot_via_persisted_state():
    """The last-reboot time is on disk, so a reboot loop cannot escape the rate limit."""
    state_path = (
        Path(tempfile.gettempdir())
        / f"jts-test-supervisor-reboot-{uuid.uuid4().hex}.json"
    )
    sup1 = _FakeSupervisor(rate_limit_sec=86_400.0, reboot_state_path=state_path)
    sup1.now = 1000.0
    sup1.probe_results = [(False, True)] * 3
    for _ in range(3):
        await sup1._tick()
    assert sup1.reboot_calls == 1
    assert _read_reboot_state(state_path) == 1000.0

    # CLOCK_MONOTONIC starts again near 0 at each boot, so the persisted time is wall-clock time.
    sup2 = _FakeSupervisor(rate_limit_sec=86_400.0, reboot_state_path=state_path)
    assert sup2.last_reboot_at == 1000.0
    sup2.now = 1000.0 + 210.0
    sup2.probe_results = [(False, True)] * 3
    for _ in range(3):
        await sup2._tick()
    assert sup2.reboot_calls == 0
    assert sup2.suppressed_count >= 1


async def test_reboot_window_persists_across_instance_past_window_allows_reboot():
    state_path = (
        Path(tempfile.gettempdir())
        / f"jts-test-supervisor-reboot-{uuid.uuid4().hex}.json"
    )
    sup1 = _FakeSupervisor(rate_limit_sec=86_400.0, reboot_state_path=state_path)
    sup1.now = 1000.0
    sup1.probe_results = [(False, True)] * 3
    for _ in range(3):
        await sup1._tick()
    assert sup1.reboot_calls == 1

    sup2 = _FakeSupervisor(rate_limit_sec=86_400.0, reboot_state_path=state_path)
    sup2.now = 1000.0 + 86_400.0 + 1.0
    sup2.probe_results = [(False, True)] * 3
    for _ in range(3):
        await sup2._tick()
    assert sup2.reboot_calls == 1


def test_restored_reboot_state_logs_breadcrumb(caplog):
    """The breadcrumb tells an operator that this process came back from a supervisor reboot."""
    state_path = (
        Path(tempfile.gettempdir())
        / f"jts-test-supervisor-reboot-{uuid.uuid4().hex}.json"
    )
    # A recent time, so the logged age is small and not negative against the real wall clock.
    reboot_at = round(time.time() - 42.0)
    state_path.write_text(
        '{"last_reboot_at": %d.0}' % reboot_at, encoding="utf-8",
    )

    with caplog.at_level("INFO", logger="jasper.control.system_supervisor"):
        sup = SystemSupervisor(reboot_state_path=state_path)
    assert sup.last_reboot_at == float(reboot_at)
    fields = event_fields(caplog, "system_supervisor.reboot_state_restored")
    assert fields["last_reboot_at"] == "%d" % reboot_at
    assert fields["age"].endswith("s")


def test_no_persisted_reboot_state_logs_no_breadcrumb(caplog):
    state_path = (
        Path(tempfile.gettempdir())
        / f"jts-test-supervisor-reboot-{uuid.uuid4().hex}.json"
    )
    with caplog.at_level("INFO", logger="jasper.control.system_supervisor"):
        sup = SystemSupervisor(reboot_state_path=state_path)
    assert sup.last_reboot_at is None
    assert not event_records(caplog, "system_supervisor.reboot_state_restored")


@pytest.mark.parametrize(
    "contents",
    [
        None,  # missing/malformed is atomic_io.read_json_mapping's own contract
        '{"last_reboot_at": "nope"}',  # this site's own float-coercion fail-open
    ],
)
async def test_corrupt_or_missing_reboot_state_fails_open(contents):
    """A bad state file must never block a reboot that is needed."""
    state_path = (
        Path(tempfile.gettempdir())
        / f"jts-test-supervisor-reboot-{uuid.uuid4().hex}.json"
    )
    if contents is not None:
        state_path.write_text(contents, encoding="utf-8")
    sup = _FakeSupervisor(rate_limit_sec=86_400.0, reboot_state_path=state_path)
    assert sup.last_reboot_at is None
    sup.now = 5000.0
    sup.probe_results = [(False, True)] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.reboot_calls == 1


async def test_single_success_during_failure_streak_does_not_trigger_reboot():
    sup = _FakeSupervisor()
    sup.probe_results = [
        (False, True),
        (False, True),
        (True, True),
        (False, True),
        (False, True),
    ]
    for _ in range(5):
        await sup._tick()
    assert sup.reboot_calls == 0


async def test_snapshot_returns_expected_fields():
    sup = _FakeSupervisor()
    sup.probe_results = [(False, True)]
    await sup._tick()
    snap = sup.snapshot()
    assert snap["enabled"] is True
    assert "consecutive_failures" in snap
    assert "reboot_count" in snap
    assert "last_failed_probe" in snap
    assert "last_probe_at" in snap
    assert "suppressed_count" in snap


async def test_a_healthy_box_with_no_sshd_listener_is_not_a_wedge(
    tmp_path, monkeypatch,
):
    async def refused(*_args, **_kw):
        raise ConnectionRefusedError

    monkeypatch.setattr(asyncio, "open_connection", refused)
    monkeypatch.setattr(system_supervisor, "_read_loadavg", lambda: "")
    sup = SystemSupervisor(reboot_state_path=tmp_path / "reboot.json")
    await sup._tick()
    assert (sup.last_probe_ok, sup.last_failed_probe) == (True, None)


async def test_a_stalled_spawn_fails_the_probe_and_leaves_the_loop_free(
    tmp_path, monkeypatch,
):
    release, exec_returned = threading.Event(), threading.Event()

    def stalled_exec(*_args, **_kw):
        release.wait(5.0)
        exec_returned.set()
        raise OSError

    monkeypatch.setattr(subprocess, "Popen", stalled_exec)
    sup = SystemSupervisor(
        probe_timeout_sec=0.05, reboot_state_path=tmp_path / "reboot.json",
    )
    try:
        assert await sup.probe_spawn() is False
        assert not exec_returned.is_set()
    finally:
        release.set()


async def test_a_child_that_never_ends_fails_the_probe(tmp_path, monkeypatch):
    real_popen = subprocess.Popen
    children = []

    def never_ends(_args, **kw):
        children.append(real_popen(["/bin/sleep", "60"], **kw))
        return children[-1]

    monkeypatch.setattr(subprocess, "Popen", never_ends)
    sup = SystemSupervisor(
        probe_timeout_sec=0.1, reboot_state_path=tmp_path / "reboot.json",
    )
    assert await sup.probe_spawn() is False
    assert await asyncio.to_thread(children[0].wait, 5.0) < 0


async def test_probe_loadavg_succeeds_in_normal_conditions():
    sup = SystemSupervisor()
    # macOS has no /proc/loadavg.
    with patch("jasper.control.system_supervisor._read_loadavg",
               return_value="0.50 0.40 0.30 1/100 1\n"):
        result = await sup.probe_loadavg()
    assert result is True


def test_the_reboot_record_names_only_the_boot_after_it(monkeypatch):
    """The next boot's control start takes the record over, and a second control start keeps it.
    The boot after that drops it: a power loss leaves no record."""
    from jasper.control import reboot_record

    boot_a, boot_b, boot_c = (str(uuid.UUID(int=n)) for n in (1, 2, 3))
    Path(os.environ["JASPER_FIRMWARE_RSTS"]).write_bytes(bytes.fromhex("00001000"))

    def boot(boot_id: str) -> None:
        monkeypatch.setattr(reboot_record, "read_current_boot_id", lambda: boot_id)

    boot(boot_a)
    reboot_record.write(reboot_record.CAUSE_SUPERVISOR, "spawn")
    reboot_record.take_over()
    assert reboot_record.read_last_boot().cause == "unknown"  # still this boot's

    boot(boot_b)
    reboot_record.take_over()
    reboot_record.take_over()
    last = reboot_record.read_last_boot()
    assert (last.cause, last.detail, last.boot_id, last.firmware_reset_status) == (
        "supervisor", "spawn", boot_a, "00001000",
    )

    boot(boot_c)
    reboot_record.take_over()
    assert reboot_record.read_last_boot() == reboot_record.LastBoot(
        "unknown", firmware_reset_status="00001000",
    )
