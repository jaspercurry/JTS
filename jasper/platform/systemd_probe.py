# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read-side ``systemctl`` probes: ``is-active`` / ``is-enabled`` / ``is-failed``.

Verbs belong to :mod:`jasper.platform.restart_broker`; ``systemctl show`` records and
properties belong to :mod:`jasper.platform.service_units`.
"""
from __future__ import annotations

import asyncio
import contextlib
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

#: What a probe that could not reach systemd reports. ``systemctl is-active`` never prints
#: this for a unit it resolved.
UNKNOWN = "unknown"

#: ``systemctl is-active`` exits 0 for exactly these (systemd's own ``active_states[]``).
_RUNNING = frozenset({"active", "reloading"})
_RUNNING_OR_STARTING = _RUNNING | {"activating"}

#: The state words :func:`unit_query` classifies as True/False, keyed by query verb.
_QUERY_TRUE_STATES: dict[str, frozenset[str]] = {
    "is-active": frozenset({"active"}),
    "is-enabled": frozenset({"enabled", "enabled-runtime"}),
    "is-failed": frozenset({"failed"}),
}
_QUERY_FALSE_STATES: dict[str, frozenset[str]] = {
    "is-active": frozenset({"inactive", "failed"}),
    "is-enabled": frozenset({
        "alias", "static", "indirect", "disabled", "generated", "transient",
        "linked", "linked-runtime", "masked", "masked-runtime", "not-found",
    }),
    "is-failed": frozenset({
        "active", "activating", "deactivating", "inactive", "maintenance",
        "reloading",
    }),
}


@dataclass(frozen=True)
class UnitState:
    """One ``systemctl <query> <unit>`` read: the state word, or why there is none.

    ``word`` is ``None`` ONLY when the spawn itself failed; then ``error`` carries it
    (``FileNotFoundError`` for a box without systemctl). No classifier here reads ``rc``:
    all three queries exit non-zero for legitimate FALSE words, so a manager/D-Bus error
    must not masquerade as disabled or inactive.
    """

    query: str
    word: str | None
    error: BaseException | None = None
    rc: int | None = None
    stderr: str = ""


def unit_state(query: str, unit: str, *, timeout: float) -> UnitState:
    """Run one ``systemctl <query> <unit>``. A missing ``systemctl``, a timeout or a manager
    error is reported, never raised."""
    try:
        proc = subprocess.run(
            ["systemctl", query, unit],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return UnitState(query=query, word=None, error=e)
    return UnitState(
        query=query,
        word=(proc.stdout or "").strip().lower(),
        rc=proc.returncode,
        stderr=(proc.stderr or "").strip(),
    )


async def async_unit_probe(
    query: str, unit: str, *, timeout: float,
) -> subprocess.CompletedProcess[str] | None:
    """:func:`unit_state` without blocking the loop; kill and reap on timeout/cancel."""
    args = ["systemctl", query, unit]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, TimeoutError):
        return None
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await proc.communicate()
    except (asyncio.CancelledError, TimeoutError) as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(TimeoutError, OSError):
            async with asyncio.timeout(1.0):
                await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None
    return subprocess.CompletedProcess(
        args, cast(int, proc.returncode),
        stdout=stdout.decode("utf-8", "replace"),
        stderr=stderr.decode("utf-8", "replace"),
    )


def unit_states(units: Sequence[str], *, timeout: float) -> dict[str, str]:
    """``systemctl is-active <units…>`` as ``{unit: state word}``, in one spawn: it prints
    one line per argument, in order.

    The exit code is non-zero whenever any unit is not active, so only stdout is read.
    Absent systemd, a timeout or a line-count mismatch makes every unit :data:`UNKNOWN`.
    """
    if not units:
        return {}
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", *units],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return {unit: UNKNOWN for unit in units}
    lines = proc.stdout.splitlines()
    if len(lines) != len(units):
        return {unit: UNKNOWN for unit in units}
    return {unit: (lines[i].strip() or UNKNOWN) for i, unit in enumerate(units)}


def state_is_live(state: str, *, activating_is_live: bool) -> bool:
    """Whether an ``is-active`` word counts as running."""
    live = _RUNNING_OR_STARTING if activating_is_live else _RUNNING
    return state in live


def unit_query(result: UnitState) -> bool | None:
    """Tri-state truth for one :func:`unit_state` read: None when systemd could not be asked,
    or answered a word that neither table lists."""
    if result.word is None:
        return None
    if result.word in _QUERY_TRUE_STATES.get(result.query, frozenset()):
        return True
    if result.word in _QUERY_FALSE_STATES.get(result.query, frozenset()):
        return False
    return None


def unit_active(unit: str, *, timeout: float, activating_is_live: bool) -> bool:
    """Whether ``unit`` counts as running. A failed probe is never live.

    ``activating_is_live`` is the verdict on a ``Type=oneshot`` whose foreground command has
    not exited yet: True for job liveness (a multi-minute install must not look
    interrupted), False for readiness.
    """
    state = unit_state("is-active", unit, timeout=timeout).word
    return state_is_live(state or UNKNOWN, activating_is_live=activating_is_live)
