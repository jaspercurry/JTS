# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runs the registered jasper-doctor checks — crash isolation (so one
crashing check cannot abort the run), profile skips, the probe filter,
bounded concurrency, exclusive lanes and the per-row timeout — and returns
the results in registry order.

Check membership and order are owned by
:mod:`~jasper.cli.doctor._registry`."""
from __future__ import annotations

import asyncio
import contextlib
import threading
from dataclasses import dataclass, replace
from functools import partial
from types import SimpleNamespace
from typing import Any, Callable

from ...voice.config import Config
from jasper.platform.doctor_contract import REASON_BLOCKED
from jasper.identity.install_profile import (
    is_streambox_install_profile,
    read_install_profile,
)

from ._evidence import (
    DOCTOR_CHECK_TIMEOUT_SECONDS,
    DOCTOR_MAX_CONCURRENCY,
    PROBES_NOT_RUN,
    evidence,
)
from ._registry import (
    STREAMBOX_OMITTED_DOCTOR_CHECKS,
    STREAMBOX_OMITTED_DOCTOR_MODULES,
    GateVerdict,
    module_gate,
    registered_checks,
)
from ._shared import (
    CheckResult,
    REASON_CHECK_CRASHED,
    REASON_CHECK_TIMED_OUT,
    REASON_NOT_INSTALLED,
    exception_detail,
)


# The row that says why the voice Config could not be built.
_VOICE_CONFIG_ROW_ID = "check_voice_config"


def _crashed_check_result(name: str, exc: BaseException) -> CheckResult:
    return CheckResult(
        name,
        "fail",
        f"check crashed: {exception_detail(exc)}",
        reason=REASON_CHECK_CRASHED,
    )


def _check_name(check: Callable[[], CheckResult]) -> str:
    name = getattr(check, "__name__", "doctor check")
    if name.startswith("check_"):
        name = name[len("check_"):]
    return name.replace("_", " ")


def _registered_check_name(entry) -> str:
    """One naming rule for every calling convention, so a check cannot be
    named one thing on a full box and another on a streambox."""
    return entry.label or _check_name(entry.func)


def _profile_skip_result(entry, *, detail: str) -> CheckResult:
    return CheckResult(
        _registered_check_name(entry),
        "skipped",
        detail,
        reason=REASON_NOT_INSTALLED,
    )


def _omitted_on_streambox(entry) -> bool:
    return (
        entry.module in STREAMBOX_OMITTED_DOCTOR_MODULES
        or entry.id in STREAMBOX_OMITTED_DOCTOR_CHECKS
    )


def _doctor_skip_detail(entry, install_profile: str) -> str:
    if is_streambox_install_profile(install_profile) and _omitted_on_streambox(entry):
        return "not installed (streambox profile)"
    return ""


@dataclass(frozen=True)
class _RunnableDoctorCheck:
    name: str
    check: Callable[[], Any]
    id: str = ""
    module: str = ""
    needs: tuple[str, ...] = ()
    is_async: bool = False
    exclusive_group: str = ""
    timeout_s: float = 0.0
    probe: bool = False


def _already_decided(result: CheckResult) -> CheckResult:
    return result


def _module_verdict(module: str) -> tuple[GateVerdict, frozenset[str]]:
    """The module gate's verdict; a gate that raises is ``unknown``, so the
    module runs under one warn row."""
    gate = module_gate(module)
    if gate is None:
        return GateVerdict("on"), frozenset()
    try:
        return gate.fn(), gate.runs_when_off
    except Exception as exc:  # noqa: BLE001
        return (
            GateVerdict("unknown", "module_gate_failed", {"error": type(exc).__name__}),
            gate.runs_when_off,
        )


def _gate_row(module: str, verdict: GateVerdict) -> _RunnableDoctorCheck:
    off = verdict.state == "off"
    row = CheckResult(
        module, "skipped" if off else "warn",
        "switched off" if off else "on/off state could not be read",
        reason=verdict.reason, evidence=verdict.evidence,
    )
    return _RunnableDoctorCheck(
        module, partial(_already_decided, row),
        id=f"check_{module}_module", module=module,
    )


def _build_doctor_checks(
    cfg: Config | SimpleNamespace,
    install_profile: str,
    *,
    core_only: bool = False,
    only: str | None = None,
    config_row: CheckResult | None = None,
) -> list[_RunnableDoctorCheck]:
    checks: list[_RunnableDoctorCheck] = []
    if config_row is not None:
        checks.append(_RunnableDoctorCheck(
            config_row.name, partial(_already_decided, config_row),
            id=_VOICE_CONFIG_ROW_ID, module="voice",
        ))
    gates: dict[str, tuple[GateVerdict, frozenset[str]]] = {}
    for entry in registered_checks(core_only=core_only, only=only):
        name = _registered_check_name(entry)
        skip_detail = _doctor_skip_detail(entry, install_profile)
        if skip_detail:
            skipped = _profile_skip_result(entry, detail=skip_detail)
            checks.append(_RunnableDoctorCheck(
                name, partial(_already_decided, skipped),
                id=entry.id, module=entry.module,
            ))
            continue
        if entry.module not in gates:
            gates[entry.module] = _module_verdict(entry.module)
            if gates[entry.module][0].state != "on":
                checks.append(_gate_row(entry.module, gates[entry.module][0]))
        verdict, runs_when_off = gates[entry.module]
        if verdict.state == "off" and entry.id not in runs_when_off:
            continue
        needs = entry.needs
        if entry.needs_cfg and _omitted_on_streambox(entry):
            needs = (_VOICE_CONFIG_ROW_ID, *needs)
        checks.append(
            _RunnableDoctorCheck(
                name,
                partial(entry.func, cfg) if entry.needs_cfg else entry.func,
                id=entry.id,
                module=entry.module,
                needs=needs,
                is_async=entry.is_async,
                exclusive_group=entry.exclusive_group,
                timeout_s=entry.timeout_s,
                probe=entry.probe,
            )
        )
    return checks


def _settle(future: asyncio.Future, result: Any, exc: BaseException | None) -> None:
    if future.done():
        return
    if exc is None:
        future.set_result(result)
    else:
        future.set_exception(exc)


async def _in_daemon_thread(fn: Callable[[], CheckResult]) -> CheckResult:
    """``asyncio.to_thread`` on a daemon thread: ``asyncio.run`` joins
    default-executor threads for up to 300 s at shutdown, which would hold
    the report (and ``--core``'s verdict line) behind a timed-out row."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def _run() -> None:
        result: Any = None
        exc: BaseException | None = None
        try:
            result = fn()
        except BaseException as e:  # noqa: BLE001
            exc = e
        with contextlib.suppress(RuntimeError):  # the loop already closed
            loop.call_soon_threadsafe(_settle, future, result, exc)

    threading.Thread(target=_run, daemon=True).start()
    return await future


async def _run_runnable_doctor_check(
    runnable: _RunnableDoctorCheck,
) -> CheckResult:
    try:
        if runnable.is_async:
            return await runnable.check()
        return await _in_daemon_thread(runnable.check)
    except Exception as e:  # noqa: BLE001
        return _crashed_check_result(runnable.name, e)


async def _run_runnable_with_timeout(
    runnable: _RunnableDoctorCheck,
    timeout: float,
) -> CheckResult:
    # Outer row-level guard only: a worker already inside a blocking syscall
    # keeps running after its row times out. Blocking probes must stay
    # bounded by their own subprocess/socket timeouts too.
    try:
        return await asyncio.wait_for(
            _run_runnable_doctor_check(runnable),
            timeout=timeout,
        )
    except TimeoutError:
        return CheckResult(
            runnable.name,
            "fail",
            f"check timed out after {timeout:g}s",
            reason=REASON_CHECK_TIMED_OUT,
        )


async def _run_runnable_bounded(
    runnable: _RunnableDoctorCheck,
    semaphore: asyncio.Semaphore,
    exclusive_locks: dict[str, asyncio.Lock],
    timeout: float,
) -> CheckResult:
    timeout = max(runnable.timeout_s, timeout)
    async with semaphore:
        if runnable.exclusive_group:
            async with exclusive_locks[runnable.exclusive_group]:
                return await _run_runnable_with_timeout(runnable, timeout)
        return await _run_runnable_with_timeout(runnable, timeout)


async def _run_after_needs(
    runnable: _RunnableDoctorCheck,
    needed: dict[str, asyncio.Future],
    *run_args: Any,
) -> CheckResult:
    """The row, or a ``skipped`` row naming the first needed row that failed
    (ADR-0488). Waits before taking a concurrency slot, so a dependent never
    holds one while its root runs."""
    for need, future in needed.items():
        if (await future).status == "fail":
            result = CheckResult(
                runnable.name, "skipped", f"not run: {need} failed",
                reason=REASON_BLOCKED, evidence={"blocked_by": need},
            )
            break
    else:
        result = await _run_runnable_bounded(runnable, *run_args)
    return replace(result, id=runnable.id, module=runnable.module)


async def run_async(
    cfg: Config | SimpleNamespace,
    *,
    core_only: bool = False,
    only: str | None = None,
    probe: bool = False,
    config_row: CheckResult | None = None,
    max_concurrency: int = DOCTOR_MAX_CONCURRENCY,
    check_timeout: float = DOCTOR_CHECK_TIMEOUT_SECONDS,
) -> list[CheckResult]:
    """Run every registered check and return the results in registry order.

    Checks run concurrently (most are subprocess/socket/file probes) but
    results are gathered in registry order so CLI and dashboard output stay
    stable. ``exclusive_group=`` serializes hardware-sensitive probes within
    that lane while unrelated checks continue. ``check_timeout`` is every
    row's hang guard; a check registered with ``timeout_s=`` runs under the
    longer of the two. ``only``, when given, restricts the run to that one
    module (see ``registered_checks``). A check waits on the rows it
    ``needs=`` that come before it in registry order. A ``probe=True``
    check runs only with ``probe``, ``core_only`` (whose checks are all core)
    or ``only`` (a named module runs all its rows); the count left out is
    the run's ``probes_not_run`` memo. ``config_row``, when given, is the failed
    row for a voice Config that could not be built: ``cfg`` is then the local
    audio surface, and that row blocks the checks a streambox omits.
    """
    evidence.reset()
    install_profile = read_install_profile()
    built = _build_doctor_checks(
        cfg, install_profile, core_only=core_only, only=only,
        config_row=config_row,
    )
    checks = [c for c in built if probe or core_only or only or not c.probe]
    evidence.seed(PROBES_NOT_RUN, len(built) - len(checks))
    semaphore = asyncio.Semaphore(max_concurrency)
    exclusive_locks = {
        c.exclusive_group: asyncio.Lock()
        for c in checks
        if c.exclusive_group
    }
    futures: list[asyncio.Future] = []
    by_id: dict[str, asyncio.Future] = {}
    for c in checks:
        needed = {n: by_id[n] for n in c.needs if n in by_id}
        future = asyncio.ensure_future(_run_after_needs(
            c, needed, semaphore, exclusive_locks, check_timeout,
        ))
        futures.append(future)
        by_id[c.id] = future
    return list(await asyncio.gather(*futures))
