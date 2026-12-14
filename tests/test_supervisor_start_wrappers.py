# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from jasper.control import (
    grouping_supervisor,
    shairport_supervisor,
    system_supervisor,
)
from jasper.multiroom import config as grouping_config
from jasper.multiroom.config import GroupingConfig, is_active_member


_STARTERS = [
    (shairport_supervisor, "ShairportSupervisor", "shairport-supervisor",
     "shairport.thread_crash"),
    (system_supervisor, "SystemSupervisor", "system-supervisor",
     "system_supervisor.thread_crash"),
]

_RUN_CASES: list[
    tuple[
        ModuleType,
        Callable[[Path], object],
        str,
        str,
        dict[str, object],
    ]
] = [
    (
        shairport_supervisor,
        lambda _path: shairport_supervisor.ShairportSupervisor(
            interval_sec=31.0,
            jitter_sec=4.0,
            failure_threshold=5,
            rate_limit_sec=601.0,
            cold_start_sec=61.0,
        ),
        "shairport.start",
        "shairport.tick_crash",
        {"interval": "31s", "threshold": 5, "rate_limit": "601s"},
    ),
    (
        grouping_supervisor,
        lambda _path: grouping_supervisor.GroupingSupervisor(
            interval_sec=31.0,
            jitter_sec=4.0,
            starved_threshold=5,
            kick_rate_limit_sec=601.0,
            cold_start_sec=61.0,
        ),
        "grouping_supervisor.start",
        "grouping_supervisor.tick_crash",
        {"interval": "31s", "threshold": 5, "rate_limit": "601s"},
    ),
    (
        system_supervisor,
        lambda path: system_supervisor.SystemSupervisor(
            interval_sec=31.0,
            jitter_sec=4.0,
            failure_threshold=5,
            rate_limit_sec=601.0,
            cold_start_sec=61.0,
            reboot_state_path=path,
        ),
        "system_supervisor.start",
        "system_supervisor.tick_crash",
        {
            "interval": "31s",
            "threshold": 5,
            "rate_limit": "601s",
            "cold_start": "61s",
        },
    ),
]


@pytest.mark.parametrize(
    ("module", "factory", "start_event", "tick_crash_event", "start_fields"),
    _RUN_CASES,
)
async def test_run_wrapper_preserves_local_runtime_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    module: ModuleType,
    factory: Callable[[Path], object],
    start_event: str,
    tick_crash_event: str,
    start_fields: dict[str, object],
) -> None:
    captured: dict[str, object] = {}

    async def fake_run_supervisor_loop(**kwargs: object) -> None:
        captured.update(kwargs)

    supervisor = factory(tmp_path / "reboot-state.json")
    monkeypatch.setattr(module, "run_supervisor_loop", fake_run_supervisor_loop)

    await supervisor.run()

    assert captured["tick"].__self__ is supervisor
    assert captured["cold_start_sec"] == 61.0
    assert captured["interval_sec"] == 31.0
    assert captured["jitter_sec"] == 4.0
    assert captured["logger"] is module.logger
    assert captured["start_event"] == start_event
    assert captured["tick_crash_event"] == tick_crash_event
    assert captured["start_fields"] == start_fields


class _FakeSupervisor:
    constructed: list[object] = []

    def __init__(self) -> None:
        self.constructed.append(self)

    async def run(self) -> None:
        return None

    def snapshot(self) -> dict[str, Any]:
        return {"enabled": True}


@pytest.mark.parametrize(
    ("module", "class_name", "task_name", "crash_event"), _STARTERS,
)
def test_start_runs_once_with_local_runtime_identity(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    class_name: str,
    task_name: str,
    crash_event: str,
) -> None:
    starts: list[dict[str, object]] = []
    monkeypatch.setattr(_FakeSupervisor, "constructed", [])
    monkeypatch.setattr(module, "_supervisor", None)
    monkeypatch.setattr(module, class_name, _FakeSupervisor)
    monkeypatch.setattr(module, "spawn_on_control_loop", lambda **kw: starts.append(kw))

    module.start_supervisor()
    module.start_supervisor()

    assert _FakeSupervisor.constructed == [module._supervisor]
    assert len(starts) == 1
    assert starts[0]["target"].__self__ is module._supervisor
    assert starts[0]["name"] == task_name
    assert starts[0]["logger"] is module.logger
    assert starts[0]["crash_event"] == crash_event


def _grouping(enabled: bool) -> GroupingConfig:
    cfg = GroupingConfig(
        enabled=enabled, role="follower", channel="left", bond_id="b1",
        leader_addr="leader.local", buffer_ms=400, codec="flac", error=None,
    )
    assert is_active_member(cfg) is enabled
    return cfg


def test_grouping_supervisor_runs_only_while_an_active_bond_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[dict[str, object]] = []
    cancelled: list[bool] = []

    class _Task:
        def cancel(self) -> bool:
            cancelled.append(True)
            return True

    def fake_spawn(**kwargs: object) -> _Task:
        starts.append(kwargs)
        return _Task()

    monkeypatch.setattr(_FakeSupervisor, "constructed", [])
    monkeypatch.setattr(grouping_supervisor, "_supervisor", None)
    monkeypatch.setattr(grouping_supervisor, "_task", None)
    monkeypatch.setattr(grouping_supervisor, "GroupingSupervisor", _FakeSupervisor)
    monkeypatch.setattr(grouping_supervisor, "spawn_on_control_loop", fake_spawn)

    grouping_supervisor.sync_supervisor(_grouping(False))
    assert starts == [] and _FakeSupervisor.constructed == []
    assert grouping_supervisor.snapshot() == {"enabled": False}

    grouping_supervisor.sync_supervisor(_grouping(True))
    grouping_supervisor.sync_supervisor(_grouping(True))
    assert len(starts) == 1
    assert starts[0]["name"] == "grouping-supervisor"
    assert starts[0]["crash_event"] == "grouping_supervisor.thread_crash"
    assert grouping_supervisor.snapshot() == {"enabled": True}

    grouping_supervisor.sync_supervisor(_grouping(False))
    assert cancelled == [True]
    assert grouping_supervisor.snapshot() == {"enabled": False}


def test_grouping_supervisor_schedules_nothing_without_a_grouping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def fail_spawn(**_kwargs: object) -> None:
        raise AssertionError("a solo speaker must not schedule the supervisor")

    monkeypatch.setattr(grouping_supervisor, "_supervisor", None)
    monkeypatch.setattr(grouping_supervisor, "_task", None)
    monkeypatch.setattr(grouping_supervisor, "spawn_on_control_loop", fail_spawn)
    monkeypatch.setattr(
        grouping_supervisor, "load_config",
        lambda: grouping_config.load_config(str(tmp_path / "absent.env")),
    )

    grouping_supervisor.sync_supervisor()

    assert grouping_supervisor.snapshot() == {"enabled": False}


@pytest.mark.parametrize(
    "module", [shairport_supervisor, grouping_supervisor, system_supervisor],
)
def test_snapshot_wrapper_preserves_common_disabled_and_live_shapes(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
) -> None:
    state = {"enabled": True, "sentinel": module.__name__}

    class FakeSupervisor:
        def snapshot(self) -> dict[str, Any]:
            return state

    monkeypatch.setattr(module, "_supervisor", None)
    assert module.snapshot() == {"enabled": False}

    monkeypatch.setattr(module, "_supervisor", FakeSupervisor())
    assert module.snapshot() is state
