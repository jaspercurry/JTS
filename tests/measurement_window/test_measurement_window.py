# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import time

import pytest

import jasper.mux as mux_module
from jasper.measurement_window import window as coordinator
from jasper.measurement_window.window import MeasurementWindowError, measurement_window

from tests._async_wait import wait_signalled, wait_until

REAL_ACQUIRE_MEASUREMENT_GATE = coordinator._acquire_measurement_gate
REAL_RELEASE_MEASUREMENT_GATE = coordinator._release_measurement_gate

DEFAULT_OWNER = "correction-measurement"
OWNER = "doctor-aec-probe"
PAUSED = {"result": "ok", "drained": True}


class _Doors:
    """The voice socket, the mux gate and the volume hold of a window, in the
    order it used them. The last reply listed for a door repeats."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.holds: list[str] = []
        self.replies: dict[str, list] = {
            "STATUS": [{"state": "WAKE"}], "MEASURE_PAUSE": [PAUSED], "MEASURE_RESUME": [{"result": "ok"}],
            "acquire": [None], "release": [None]}

    def _answer(self, door: str, event: str):
        self.events.append(event)
        replies = self.replies[door]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def voice(self, _path, cmd, **_kwargs):
        return self._answer(cmd, cmd)

    async def acquire(self, *, gate_owner):
        self._answer("acquire", f"acquire:{gate_owner}")

    async def release(self, *, gate_owner, allow_other_owner):
        self._answer("release", f"release:{gate_owner}:{allow_other_owner}")

    async def hold(self, path: str, body: dict) -> tuple[int, dict]:
        self.holds.append(path)
        return 200, {"measurement": {"active": True, "owner": body.get("owner")}}


@pytest.fixture(autouse=True)
def doors(monkeypatch):
    doors = _Doors()
    monkeypatch.setattr(coordinator, "_voice_uds_command", doors.voice)
    monkeypatch.setattr(coordinator, "_acquire_measurement_gate", doors.acquire)
    monkeypatch.setattr(coordinator, "_release_measurement_gate", doors.release)
    monkeypatch.setattr(coordinator, "_measurement_hold_command", doors.hold)
    yield doors
    # Every window left the slot free for the next one.
    assert coordinator._window_active is False


def _lost(reason: str) -> MeasurementWindowError:
    return MeasurementWindowError("response lost", reason=reason)


async def _refused(reason: str, **window) -> None:
    with pytest.raises(MeasurementWindowError) as exc:
        async with measurement_window(**window):
            pytest.fail("the window must not open")
    assert exc.value.reason == reason


# --- a window around its body --------------------------------------------------


@pytest.mark.parametrize("ending", ["returns", "raises", "is-cancelled"])
@pytest.mark.parametrize(("window", "before", "after"), [
    ({}, ["STATUS", f"acquire:{DEFAULT_OWNER}", "MEASURE_PAUSE"], ["MEASURE_RESUME", f"release:{DEFAULT_OWNER}:False"]),
    ({"gate_owner": OWNER}, ["STATUS", f"acquire:{OWNER}", "MEASURE_PAUSE"], ["MEASURE_RESUME", f"release:{OWNER}:False"]),
    # The one mux gate is the complete music-isolation boundary.
    ({"skip_voice_pause": True}, [f"acquire:{DEFAULT_OWNER}"], [f"release:{DEFAULT_OWNER}:False"]),
    ({"skip_music_isolation": True}, ["STATUS", "MEASURE_PAUSE"], ["MEASURE_RESUME"]),
    ({"skip_voice_pause": True, "skip_music_isolation": True}, [], []),
], ids=["whole", "custom-owner", "no-voice", "no-music", "volume-hold-only"])
async def test_a_window_restores_what_it_isolated_however_its_body_ends(doors, window, before, after, ending):
    """A crash inside the measurement does not leave the speaker silent."""
    entered = asyncio.Event()

    async def measure():
        async with measurement_window(**window):
            doors.events.append("body")
            entered.set()
            if ending == "raises":
                raise RuntimeError("boom")
            if ending == "is-cancelled":
                await asyncio.Event().wait()

    task = asyncio.create_task(measure())
    await wait_signalled(entered, "window entry", producer=task)
    if ending == "is-cancelled":
        task.cancel()
    (result,) = await asyncio.gather(task, return_exceptions=True)

    assert type(result) is {
        "returns": type(None), "raises": RuntimeError, "is-cancelled": asyncio.CancelledError}[ending]
    assert doors.events == [*before, "body", *after]
    assert doors.holds == ["/measurement/hold", "/measurement/release"]


@pytest.mark.parametrize(("window", "refresh", "lease", "restored"), [
    # Human capture setup may outlast the voice daemon's auto-clear timer.
    ({"skip_music_isolation": True}, "MEASUREMENT_LEASE_REFRESH_SEC", "MEASURE_PAUSE", "MEASURE_RESUME"),
    ({"skip_voice_pause": True, "gate_owner": OWNER}, "MEASUREMENT_GATE_REFRESH_SEC", f"acquire:{OWNER}",
     f"release:{OWNER}:False"),
], ids=["voice", "mux"])
async def test_a_long_window_renews_each_lease_until_it_closes(monkeypatch, doors, window, refresh, lease, restored):
    """The body waits for the renewal itself: a fixed wall-clock window races
    the real refresh loop (#1909)."""
    monkeypatch.setattr(coordinator, refresh, 0.01)
    async with measurement_window(**window):
        await wait_until(lambda: doors.events.count(lease) >= 2)
    assert doors.events[-1] == restored


# --- a window that cannot open -------------------------------------------------


@pytest.mark.parametrize("status,reason", [
    (FileNotFoundError("no voice daemon"), "voice_status_unavailable"),
    (RuntimeError("empty response"), "voice_status_unavailable"),
    ({}, "voice_status_invalid"),
    ({"state": "UNKNOWN"}, "voice_status_invalid"),
    # Yanking a session would orphan the user's turn.
    ({"state": "SESSION", "spend_allowed": True}, "voice_session_active"),
], ids=["unreachable", "malformed", "missing", "unknown", "session"])
async def test_a_voice_status_that_is_not_idle_refuses_before_the_mux_gate(doors, status, reason):
    doors.replies["STATUS"] = [status, {"state": "WAKE"}]
    await _refused(reason)
    assert doors.events == ["STATUS"]
    # A refusal frees the window for the next measurement.
    async with measurement_window():
        pass


@pytest.mark.parametrize("pause_reply", [
    FileNotFoundError("no voice daemon"), RuntimeError("empty response"), {}, {"result": "BUSY"}, {"result": "ok"},
    {"result": "ok", "drained": False},
], ids=["unreachable", "malformed", "missing", "busy", "missing-drain-proof", "drain-timeout"])
async def test_pause_failure_resumes_and_releases_exact_owner(doors, pause_reply):
    doors.replies["MEASURE_PAUSE"] = [pause_reply]
    await _refused("voice_pause_failed", gate_owner=OWNER)
    assert doors.events == [
        "STATUS", f"acquire:{OWNER}", "MEASURE_PAUSE", "MEASURE_RESUME", f"release:{OWNER}:False"]


@pytest.mark.parametrize(("window", "owner"), [({}, DEFAULT_OWNER), ({"gate_owner": OWNER}, OWNER)])
async def test_an_indeterminate_acquire_runs_owner_scoped_cleanup(doors, window, owner):
    doors.replies["acquire"] = [_lost("gate_acquire_failed")]
    await _refused("gate_acquire_failed", skip_voice_pause=True, **window)
    assert doors.events == [f"acquire:{owner}", f"release:{owner}:True"]


async def test_a_failed_gate_release_surfaces_and_frees_the_window(doors):
    doors.replies["release"] = [_lost("gate_release_failed"), None]
    with pytest.raises(MeasurementWindowError) as exc:
        async with measurement_window(skip_voice_pause=True):
            pass
    assert exc.value.reason == "gate_release_failed"
    async with measurement_window(skip_voice_pause=True):
        pass


# --- one window at a time ------------------------------------------------------


async def test_a_second_window_is_refused_until_the_first_has_restored(monkeypatch, doors):
    """Whichever exits first would send MEASURE_RESUME and release the mux gate
    while the other still measures."""
    restoring, release = asyncio.Event(), asyncio.Event()

    async def slow_gate_release(**_kwargs):
        restoring.set()
        await release.wait()

    monkeypatch.setattr(coordinator, "_release_measurement_gate", slow_gate_release)

    async def first():
        async with measurement_window(skip_voice_pause=True):
            await _refused("measurement_in_progress", skip_voice_pause=True, skip_music_isolation=True)

    task = asyncio.create_task(first())
    await wait_signalled(restoring, "the first window's mux-gate release entered", producer=task)
    await _refused("measurement_in_progress", skip_voice_pause=True, skip_music_isolation=True)

    release.set()
    await task
    async with measurement_window(skip_voice_pause=True, skip_music_isolation=True):
        pass


# --- the mux socket behind the gate --------------------------------------------


@pytest.fixture
def mux(monkeypatch):
    """The mux socket: canned replies, and the commands sent."""
    def arm(*replies) -> list[tuple[str, dict]]:
        left, sent = list(replies), []

        async def command(value, **kwargs):
            sent.append((value, kwargs))
            reply = left.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr(coordinator, "_mux_socket_command", command)
        monkeypatch.setattr(coordinator, "MEASUREMENT_GATE_RETRY_SEC", 0)
        return sent

    return arm


def _held_by(owner: str | None) -> dict:
    return {"active_source": "correction" if owner else "idle", "test_source": "correction" if owner else None,
            "test_owner": owner}


@pytest.mark.parametrize(("gate", "owner"), [({}, DEFAULT_OWNER), ({"gate_owner": OWNER}, OWNER)])
async def test_measurement_gate_uses_mux_owned_diagnostic_selection(mux, gate, owner):
    sent = mux(_held_by(owner), _held_by(owner), _held_by(None))
    await REAL_ACQUIRE_MEASUREMENT_GATE(**gate)
    assert sent == [(f"TEST_SELECT correction {owner}", {"timeout": 3.0})]

    # A release is asked for until the gate reads clear.
    await REAL_RELEASE_MEASUREMENT_GATE(**gate)
    assert [value for value, _kwargs in sent[1:]] == [f"TEST_RELEASE {owner}"] * 2


async def test_measurement_gate_refuses_unconfirmed_selection(mux):
    mux({"active_source": "airplay", "test_source": None})
    with pytest.raises(MeasurementWindowError) as exc:
        await REAL_ACQUIRE_MEASUREMENT_GATE()
    assert exc.value.reason == "gate_not_confirmed"


@pytest.mark.parametrize(("owner", "foreign"), [
    (DEFAULT_OWNER, "active-speaker-commissioning"), (OWNER, DEFAULT_OWNER)])
async def test_indeterminate_acquire_cleanup_never_releases_other_owner(mux, owner, foreign):
    sent = mux(RuntimeError(f"owned by {foreign}"), _held_by(foreign))
    await REAL_RELEASE_MEASUREMENT_GATE(gate_owner=owner, allow_other_owner=True)
    assert [value for value, _kwargs in sent] == [f"TEST_RELEASE {owner}", "STATUS"]


# --- a lease that is lost --------------------------------------------------------


async def test_voice_renewal_failure_aborts_and_restores(monkeypatch, doors):
    doors.replies["MEASURE_PAUSE"] = [PAUSED, RuntimeError("renewal lost")]
    monkeypatch.setattr(coordinator, "MEASUREMENT_LEASE_REFRESH_SEC", 0.005)
    with pytest.raises(MeasurementWindowError) as exc:
        async with measurement_window(gate_owner=OWNER):
            await asyncio.sleep(1.0)
    assert exc.value.reason == "voice_lease_lost"
    assert doors.events.count("MEASURE_PAUSE") >= 2
    assert {"MEASURE_RESUME", f"release:{OWNER}:False"} <= set(doors.events)


async def test_sustained_mux_renewal_failure_aborts_before_lease_expiry(monkeypatch, doors):
    doors.replies["acquire"] = [None, _lost("gate_acquire_failed")]
    monkeypatch.setattr(coordinator, "MEASUREMENT_GATE_REFRESH_SEC", 0.005)
    monkeypatch.setattr(coordinator, "MEASUREMENT_LEASE_RETRY_SEC", 0.005)
    monkeypatch.setattr(coordinator, "MEASUREMENT_GATE_ABORT_SEC", 0.02)

    started = time.monotonic()
    with pytest.raises(MeasurementWindowError) as exc:
        async with measurement_window(skip_voice_pause=True):
            await asyncio.sleep(1.0)

    assert exc.value.reason == "gate_lease_lost"
    assert time.monotonic() - started < 0.5
    assert len(doors.events) >= 3
    assert [event for event in doors.events if event.startswith("release")] == [f"release:{DEFAULT_OWNER}:False"]


def test_mux_gate_abort_ladder_fires_before_mux_lease_expiry():
    """Pin the ladder's worst-case abort time, not the constants' ordering."""

    refresh = coordinator.MEASUREMENT_GATE_REFRESH_SEC
    abort = coordinator.MEASUREMENT_GATE_ABORT_SEC
    retry = coordinator.MEASUREMENT_LEASE_RETRY_SEC
    command = coordinator.MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC
    assert 0 < refresh
    assert 0 < retry
    assert 0 < command

    # Recovery: the first failed check lands under the deadline.
    assert refresh + command < abort

    # Safety: the latest possible abort still precedes mux reopening music.
    # Two COMMAND_TIMEOUTs: the aborting acquire, and the renewal round trip
    # during which mux's lease was already running (see the docstring).
    assert abort + retry + 2 * command < mux_module.FANIN_TEST_LEASE_SEC


def _simulate_gate_abort(monkeypatch, acquire_costs: tuple[float, ...]) -> float:
    """Run the REAL refresh loop on a virtual clock; return the abort instant."""

    clock = {"t": 0.0}
    aborted: list[float] = []
    real_sleep = asyncio.sleep
    real_create_task = asyncio.create_task
    hold_task: list[asyncio.Task] = []

    def tracking_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        if getattr(coro, "__name__", "") == "_refresh_measurement_hold":
            hold_task.append(task)
        return task

    async def fake_sleep(delay, *args, **kwargs):
        if not hold_task or asyncio.current_task() is not hold_task[0]:
            clock["t"] += float(delay)
        await real_sleep(0)  # yield without advancing the modelled clock

    class _Clock:
        @staticmethod
        def monotonic() -> float:
            return clock["t"]

    calls = {"n": 0}

    async def acquire(**_kwargs) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            return  # the enter-path acquire succeeds; the lease starts here
        clock["t"] += acquire_costs[(calls["n"] - 2) % len(acquire_costs)]
        raise _lost("gate_acquire_failed")

    async def hold_unavailable(path: str, body: dict) -> tuple[int, dict]:
        # This simulation is about the MUX ladder; the volume hold is not part
        # of it. Its task still exists and still sleeps (see the docstring) —
        # `fake_sleep` is what keeps those sleeps off the ladder's clock.
        raise OSError("jasper-control not reachable in this simulation")

    monkeypatch.setattr(
        coordinator, "_measurement_hold_command", hold_unavailable,
    )
    monkeypatch.setattr(coordinator, "_acquire_measurement_gate", acquire)
    monkeypatch.setattr(coordinator, "time", _Clock)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(asyncio, "create_task", tracking_create_task)

    async def drive() -> None:
        never = asyncio.Event()  # only the abort ends the body
        async with measurement_window(skip_voice_pause=True):
            try:
                await never.wait()
            except asyncio.CancelledError:
                aborted.append(clock["t"])  # the abort cancels this entering task
                raise

    with pytest.raises((MeasurementWindowError, asyncio.CancelledError)):
        asyncio.run(drive())

    assert hold_task, (
        "the volume-hold refresh coroutine was not recognised, so its sleeps "
        "were charged to the gate ladder's clock — rename in measurement_window.py?"
    )
    assert aborted, "the ladder never aborted"
    return aborted[0]


@pytest.mark.parametrize(
    # Fractions of MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC, not bare seconds, so
    # the schedules keep their meaning if that deadline is ever retuned.
    "cost_fractions",
    [
        (0.0,),                     # socket missing — every acquire fails fast
        (1 / 3,),
        (5 / 6,),
        (1.0,),                     # every acquire burns its whole deadline
        (0.0, 1.0),                 # alternating fast/slow
        (1.0, 1 / 6, 2 / 3, 0.0),   # mixed — no schedule may exceed the bound
    ],
)
def test_gate_abort_ladder_stays_inside_its_modelled_bound(
    monkeypatch, cost_fractions,
):
    """The loop must still behave the way the arithmetic pin models it."""

    command = coordinator.MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC
    costs = tuple(fraction * command for fraction in cost_fractions)
    bound = (
        coordinator.MEASUREMENT_GATE_ABORT_SEC
        + coordinator.MEASUREMENT_LEASE_RETRY_SEC
        + command
    )

    abort_at = _simulate_gate_abort(monkeypatch, costs)

    assert abort_at >= coordinator.MEASUREMENT_GATE_ABORT_SEC
    assert abort_at < bound
    assert abort_at < mux_module.FANIN_TEST_LEASE_SEC


def test_every_deferred_relative_import_resolves():
    """The jasper-control reads are deferred, so nothing executes them here."""
    import ast
    import importlib.util
    from pathlib import Path

    source = Path(coordinator.__file__)
    package = coordinator.__name__.rpartition(".")[0]
    unresolved = []
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.ImportFrom) or not node.level:
            continue
        base = package.split(".")[: len(package.split(".")) - node.level + 1]
        dotted = ".".join([*base, *([node.module] if node.module else [])])
        try:
            found = importlib.util.find_spec(dotted) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            unresolved.append(f"line {node.lineno}: {dotted}")

    assert not unresolved, (
        "relative import does not resolve from this module's depth: "
        + "; ".join(unresolved)
    )
