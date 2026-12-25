# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ordered registry for jasper-doctor checks.

``MODULE_ROSTER`` is the display order (ADR-0233 rule 4): checks appear module by module
in roster order, and within a module in source order. Registering from a module the roster
does not name is an import-time error.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal, TypeVar

from ._shared import CheckResult, REASON_MODULE_IMPORT_FAILED, redacted_detail

F = TypeVar(
    "F", bound=Callable[..., CheckResult] | Callable[..., Awaitable[CheckResult]]
)

MODULE_ROSTER: tuple[str, ...] = (
    "env",
    "voice",
    "cues",
    "audio",
    "audio_runtime_fanin",
    "audio_runtime_camilla",
    "audio_runtime_ring",
    "audio_runtime_outputd",
    "active_speaker",
    "boot_config",
    "wake",
    "renderers",
    "privsep",
    "secret_compartments",
    "web",
    "correction",
    "memory",
    "drift",
    "units",
    "recovery",
    "aec",
    "usbsink",
    "network",
    "peering",
    "grouping",
)

_ROSTER_POSITION: dict[str, int] = {
    module: position for position, module in enumerate(MODULE_ROSTER)
}

CORE_MODULES: frozenset[str] = frozenset({
    "renderers",
    "privsep",
    "web",
    "units",
    "recovery",
    "audio_runtime_fanin",
    "audio_runtime_camilla",
    "audio_runtime_ring",
    "audio_runtime_outputd",
})

STREAMBOX_OMITTED_DOCTOR_MODULES = frozenset({
    # Not "voice": its checks gate themselves on ADR-0217
    # (streambox_awaiting_accessory) or are named in STREAMBOX_OMITTED_DOCTOR_CHECKS.
    "cues",
    "wake",
    "aec",
})

STREAMBOX_OMITTED_DOCTOR_CHECKS = frozenset({
    "check_mic_card_matches_config",
    "check_mic_capture",
    "check_tts_open",
    # These need Config fields the streambox doctor cfg
    # (_cli._local_audio_config_from_env) does not carry, so reading them would be a
    # false verdict rather than a skip. Remove once that cfg carries the fields, and gate
    # on live accessory presence like check_provider_importable instead.
    "check_provider_key",
    "check_spend_cap",
    "check_google_tokens",
    "check_google_routes",
    "check_home_assistant",
    "check_citibike",
    "check_subway",
    "check_bus",
})


@dataclass(frozen=True)
class RegisteredCheck:
    """One registry entry."""

    module: str
    func: Callable[..., CheckResult] | Callable[..., Awaitable[CheckResult]]
    needs_cfg: bool = False
    is_async: bool = False
    label: str = ""
    exclusive_group: str = ""
    timeout_s: float = 0.0
    core: bool = False
    needs: tuple[str, ...] = ()
    probe: bool = False

    @property
    def id(self) -> str:
        return self.func.__name__


_REGISTRY: list[RegisteredCheck] = []
@dataclass(frozen=True)
class GateVerdict:
    """What a module gate read (ADR-0488 decision 8). ``off`` needs positive evidence:
    the owner read the state cleanly and it says off. ``unknown`` runs the module under
    one ``warn`` row."""

    state: Literal["on", "off", "unknown"]
    reason: str = ""
    evidence: dict[str, str | int | float | bool | None] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleGate:
    fn: Callable[[], GateVerdict]
    runs_when_off: frozenset[str]


_MODULE_GATES: dict[str, ModuleGate] = {}


def doctor_module_gate(
    *, runs_when_off: tuple[str, ...] = (),
) -> Callable[[Callable[[], GateVerdict]], Callable[[], GateVerdict]]:
    """Register the decorated function as its module's gate. When it says ``off``, one
    ``skipped`` row stands in for the module's checks, except the check ids in
    ``runs_when_off``: rows that can find a leftover of the on state on an off box."""

    def register(fn: Callable[[], GateVerdict]) -> Callable[[], GateVerdict]:
        module = fn.__module__.rsplit(".", 1)[-1]
        _MODULE_GATES[module] = ModuleGate(fn, frozenset(runs_when_off))
        return fn

    return register


def module_gate(module: str) -> ModuleGate | None:
    return _MODULE_GATES.get(module)


def doctor_check(
    *,
    label: str = "",
    needs_cfg: bool = False,
    is_async: bool = False,
    exclusive_group: str = "",
    timeout_s: float = 0.0,
    core: bool = False,
    needs: tuple[str, ...] = (),
    probe: bool = False,
) -> Callable[[F], F]:
    """Register a doctor check and return it unchanged.

    Args:
        label: Display/crash label. Required for ``needs_cfg`` checks; a bare check
            derives it from ``__name__``.
        needs_cfg: True iff the check takes the ``Config`` argument.
        is_async: True for checks implemented as async callables.
        exclusive_group: Checks that share it run one at a time, for probes that can
            perturb one another at the same instant (ALSA open probes and `/proc/asound`
            ownership reads).
        timeout_s: hang guard in seconds for one row that legitimately outlasts the
            run's (``run_async(check_timeout=)``) on the smallest supported box. The row
            runs under the longer of the two. 0 means the run's guard.
        core: True iff ``--core`` runs this check (ADR-0233 rule 5). The defining module
            must be in ``CORE_MODULES``, or ``--core`` would never import it, and the
            check may take neither ``needs_cfg`` (a ``--core`` run builds no ``Config``)
            nor ``needs``.
        needs: ids of rows that must not have failed for this check to run (ADR-0488).
            Each must precede this check in roster order; one that does not, or is absent
            from the run, is not waited on.
        probe: Keeps the check out of the default run (ADR-0488 decision 6). ``--probe``
            runs it, and ``--core`` runs its own probes regardless.
    """

    def _register(fn: F) -> F:
        if core and needs_cfg:
            raise ValueError(
                f"{fn.__name__} is core=True and needs_cfg=True; --core runs "
                "with no Config built (jasper/cli/doctor/_cli.py)."
            )
        module = fn.__module__.rsplit(".", 1)[-1]
        if module not in _ROSTER_POSITION:
            raise ValueError(
                f"{module}.{fn.__name__} registers a doctor check from a "
                "module MODULE_ROSTER does not name; add the module to the "
                "roster at the position its checks should display."
            )
        if core and needs:
            raise ValueError(
                f"{fn.__name__} is core=True with needs=; --core must run "
                "every one of its checks (ADR-0248)."
            )
        _REGISTRY.append(
            RegisteredCheck(
                module=module,
                func=fn,
                needs_cfg=needs_cfg,
                is_async=is_async,
                label=label,
                exclusive_group=exclusive_group,
                timeout_s=timeout_s,
                core=core,
                needs=needs,
                probe=probe,
            )
        )
        return fn

    return _register


def registered_checks(
    *,
    core_only: bool = False,
    only: str | None = None,
) -> list[RegisteredCheck]:
    """All registered checks in canonical order, importing what it needs. The sort is
    stable over the append-ordered registry, so the sequence is independent of the order
    in which the modules were imported. ``only`` restricts both the import and the result
    to that one module, and composes with ``core_only``.
    """
    wanted = CORE_MODULES if core_only else frozenset(MODULE_ROSTER)
    if only is not None:
        wanted = wanted & {only}
    failed: dict[str, Exception] = {}
    for name in wanted:
        try:
            importlib.import_module(f".{name}", __package__)
        except Exception as e:  # noqa: BLE001
            failed[name] = e
    entries = [
        c for c in _REGISTRY
        if c.module in wanted and c.module not in failed
        and (not core_only or c.core)
    ]
    entries += [_import_failed_entry(m, e) for m, e in failed.items()]
    return sorted(entries, key=lambda c: _ROSTER_POSITION[c.module])


def _import_failed_entry(module: str, exc: Exception) -> RegisteredCheck:
    """One failing row in place of every row a module that cannot import would have
    registered, so the rest of the run still gives a verdict."""
    missing = exc.name if isinstance(exc, ImportError) and exc.name else ""
    detail = redacted_detail(
        f"module failed to import: {type(exc).__name__}"
        + (f" ({missing})" if missing else "")
    )
    label = f"{module} module"

    def check_module_import() -> CheckResult:
        return CheckResult(
            label, "fail", detail, reason=REASON_MODULE_IMPORT_FAILED,
        )

    check_module_import.__name__ = f"check_{module}_module_import"

    return RegisteredCheck(
        module=module, func=check_module_import, label=label, core=True,
    )
